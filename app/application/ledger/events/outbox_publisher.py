"""Publishing the outbox: the background pass that announces what the ledger recorded.

A pure application service over the ``EventOutbox`` and ``EventBroker``
ports — the Kafka adapter lives in ``app.infrastructure.events`` and the
unit tests drive both ports with fakes. Delivery is at-least-once: a row is
marked published only after the broker acknowledged it, and any failure
counts one attempt and leaves the row for a later cycle. A broker outage
therefore never crashes the app; it only delays announcing.
"""

import logging

from app.application.ledger.events.ledger_events import envelope_of
from app.application.ledger.events.ports import EventBroker, EventOutbox
from app.application.ledger.periodic import run_periodic

logger = logging.getLogger(__name__)

#: At most this many unpublished rows are published per cycle.
BATCH_LIMIT = 100


class OutboxPublisher:
    """Drains unpublished outbox rows to the broker, one batch per cycle."""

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
        """Publish one batch of the oldest unpublished rows; returns how many were published.

        A failing row never aborts the batch: it is counted as a failed
        attempt and stays for a later cycle. Its ``event_id`` was minted
        when it was written, so a row published twice — the broker took it
        but the acknowledgement was lost — is one event to every consumer.
        """
        published = 0
        for row in self._outbox.fetch_unpublished(self._batch_limit):
            try:
                self._broker.publish(self._topic, str(row.aggregate_id), envelope_of(row))
            except Exception as error:  # noqa: BLE001 - a broker outage must not crash the pass
                self._outbox.record_failure(row.event_id)
                logger.warning(
                    "publishing event %s (%s) failed (attempt %d): %s",
                    row.event_id,
                    row.event_type,
                    row.publish_attempts + 1,
                    error,
                )
                continue
            self._outbox.mark_published(row.event_id)
            published += 1
        return published

    async def run_forever(self, interval_seconds: float) -> None:
        """The periodic lifespan task: one batch every interval, forever."""

        def report(count: int) -> None:
            if count:
                logger.info("outbox: published %d event(s)", count)

        await run_periodic(
            self.publish_pending,
            interval_seconds,
            logger=logger,
            name="outbox publishing cycle",
            after=report,
        )
