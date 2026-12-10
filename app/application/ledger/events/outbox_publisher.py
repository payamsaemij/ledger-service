"""Publishing the outbox: the background pass that announces what the ledger recorded.

A pure application service over the ``EventOutbox`` and ``EventBroker``
ports — the Kafka adapter lives in ``app.infrastructure.events`` and the
unit tests drive both ports with fakes. Delivery is at-least-once: a row is
marked published only after the broker acknowledged it, and any failure
leaves the row for a later cycle. A broker outage therefore never crashes
the app; it only delays announcing.

Two rules keep the outbox trustworthy when publishing fails:

- The order is kept. Events are published in the order they were written,
  and the pass stops at the first row the broker did not take: nothing
  published later overtakes it. A broker that is away therefore costs one
  failed attempt per cycle, not one per row — and every row behind the
  failed one is published, in order, once the broker is back.
- An event the broker will never take as it is (``EventUnpublishableError``)
  is abandoned at once. Delivering it again would fail the same way, and
  keeping it would hold back everything behind it. An abandoned row stays
  in the outbox with the reason, and is published on a later cycle once an
  operator re-queues it (``requeue_abandoned``) — late, by then, for the
  events written after it.

Each record leaves with the trace its event was recorded in — the row's
``trace_parent``, in the record's ``traceparent`` header — so that the
service that consumes it processes the event in the trace of the request
that caused it. Nothing of the trace is in the envelope.
"""

import logging

from app.application.ledger.events.ledger_events import envelope_of
from app.application.ledger.events.ports import EventBroker, EventOutbox
from app.application.ledger.exceptions import EventUnpublishableError, described
from app.application.ledger.periodic import run_periodic

logger = logging.getLogger(__name__)

#: At most this many waiting rows are published per cycle.
BATCH_LIMIT = 100


class OutboxPublisher:
    """Drains the waiting outbox rows to the broker, one batch per cycle."""

    def __init__(
        self,
        *,
        outbox: EventOutbox,
        broker: EventBroker,
        topic: str,
        batch_limit: int = BATCH_LIMIT,
    ) -> None:
        self._outbox = outbox
        self._broker = broker
        self._topic = topic
        self._batch_limit = batch_limit

    def publish_pending(self) -> int:
        """Publish one batch of the oldest waiting rows, in order; returns how many were published.

        A row the broker did not take ends the cycle: it stays for the
        next one, together with everything behind it. Its ``event_id`` was
        minted when it was written, so a row published twice — the broker
        took it but the acknowledgement was lost — is one event to every
        consumer. A row whose event cannot be published is abandoned, and
        the rows behind it go on.
        """
        published = 0
        for row in self._outbox.fetch_unpublished(self._batch_limit):
            try:
                self._broker.publish(
                    self._topic,
                    str(row.aggregate_id),
                    envelope_of(row),
                    trace_parent=row.trace_parent,
                )
            except EventUnpublishableError as error:
                # The event itself cannot be published: kept waiting, it would
                # hold back everything behind it.
                self._outbox.abandon(row.event_id, described(error))
                logger.error(
                    "an outbox event cannot be published and is abandoned; it waits until it is"
                    " re-queued",
                    extra={"event_id": str(row.event_id), "event_type": row.event_type},
                    exc_info=error,
                )
                continue
            except Exception as error:  # noqa: BLE001 - a broker outage must not crash the pass
                self._outbox.record_failure(row.event_id, described(error))
                logger.warning(
                    "an outbox event was not published; nothing behind it is published this cycle",
                    extra={
                        "event_id": str(row.event_id),
                        "event_type": row.event_type,
                        "attempt": row.publish_attempts + 1,
                    },
                    exc_info=error,
                )
                break
            self._outbox.mark_published(row.event_id)
            published += 1
        return published

    def requeue_abandoned(self) -> int:
        """The events the publisher abandoned, back to waiting.

        For an operator, once what kept the broker from taking them is
        fixed. The next cycle publishes them in the order they were
        written, after any older event that is still waiting.
        """
        return self._outbox.requeue_abandoned()

    async def run_forever(self, interval_seconds: float) -> None:
        """The periodic lifespan task: one batch every interval, forever."""

        def report(count: int) -> None:
            if count:
                logger.info("outbox events were published", extra={"published": count})

        await run_periodic(
            self.publish_pending,
            interval_seconds,
            logger=logger,
            name="outbox publishing cycle",
            after=report,
        )
