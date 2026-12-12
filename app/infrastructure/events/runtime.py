"""Lifespan wiring for the ledger's two event workers.

Started only when ``EVENTS_ENABLED`` is true (tests and CI run with it
off). A broker that is down at start-up changes nothing here: the producer
connects lazily on the first publish and the consumer thread retries with
backoff.

The consumer keeps what it gives up on in ``dead_letter_events``, in the
ledger's own database, and retries a failing event as many times and as
patiently as ``EVENT_DELIVERY_ATTEMPTS`` and ``EVENT_RETRY_BACKOFF_SECONDS``
say. The dead letters wait there for a replay
(``ReplayDeadLettersHandler``), asked for over ``/api/v1/events``.
"""

import asyncio
import logging
from contextlib import suppress

from sqlalchemy.orm import Session, sessionmaker

from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.events.outbox_publisher import OutboxPublisher
from app.infrastructure.config import Settings
from app.infrastructure.db.repositories.dead_letter_event import SqlAlchemyDeadLetterStore
from app.infrastructure.db.repositories.outbox_event import SqlAlchemyEventOutbox
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.infrastructure.events import (
    ACCOUNT_EVENTS_CONSUMER_GROUP,
    ACCOUNT_EVENTS_TOPIC,
    LEDGER_EVENTS_TOPIC,
)
from app.infrastructure.events.broker import KafkaEventBroker
from app.infrastructure.events.consumer import EventConsumerThread, LagSample, behind_the_end
from app.infrastructure.instrumentation import Instrumentation
from app.infrastructure.tracing import Tracing

logger = logging.getLogger(__name__)

#: How long shutdown waits for the consumer thread; it is a daemon, so after
#: this it simply ends with the process (an uncommitted offset redelivers).
_CONSUMER_JOIN_SECONDS = 10.0


class EventsRuntime:
    """The two background workers: the outbox publisher task and the consumer thread."""

    def __init__(
        self,
        publisher_task: asyncio.Task,
        consumer: EventConsumerThread,
        broker: KafkaEventBroker,
    ) -> None:
        self._publisher_task = publisher_task
        self._consumer = consumer
        self._broker = broker

    @property
    def lag(self) -> LagSample | None:
        """The consumer's last measurement of how far behind its topic it is."""
        return self._consumer.lag

    async def stop(self) -> None:
        """Stop both workers, letting what they have in flight finish.

        Must run before the database engine is disposed: both workers open
        units of work, and neither may go on working after the engine is gone.
        """
        self._publisher_task.cancel()
        with suppress(asyncio.CancelledError):
            await self._publisher_task  # the periodic loop waits for a running pass
        self._consumer.stop()
        # The poll loop wakes within about a second of the stop signal, and a
        # message being handled is finished first. The join must not block the
        # event loop, so it runs in a worker thread.
        await asyncio.to_thread(self._consumer.join, _CONSUMER_JOIN_SECONDS)
        if self._consumer.is_alive():
            logger.error(
                "the events consumer did not stop in time; it is a daemon thread and ends with"
                " the process",
                extra={"waited_ms": round(_CONSUMER_JOIN_SECONDS * 1000)},
            )
        self._broker.close()


def start_events_runtime(
    settings: Settings,
    session_factory: sessionmaker[Session],
    *,
    tracing: Tracing | None = None,
    instrumentation: Instrumentation | None = None,
) -> EventsRuntime:
    """Build and start the outbox publisher and the account-events consumer.

    ``tracing`` is the application's: each message the consumer delivers is
    a span of it, in the trace the record came in, and each event the broker
    is asked to publish is one under the span that was open when the event
    was recorded. ``instrumentation`` is told what the broker answered of
    each event published, and how each delivery ended.
    """
    broker = KafkaEventBroker(
        settings.kafka_bootstrap_servers, instrumentation=instrumentation, tracing=tracing
    )
    publisher = OutboxPublisher(
        outbox=SqlAlchemyEventOutbox(session_factory),
        broker=broker,
        topic=LEDGER_EVENTS_TOPIC,
    )
    publisher_task = asyncio.create_task(
        publisher.run_forever(settings.outbox_poll_interval_seconds),
        name="ledger-outbox-publisher",
    )
    consumer = EventConsumerThread(
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id=ACCOUNT_EVENTS_CONSUMER_GROUP,
        topic=ACCOUNT_EVENTS_TOPIC,
        handler=AccountLifecycleHandler(
            lambda: SqlAlchemyUnitOfWork(session_factory)
        ).handle,
        handler_name=AccountLifecycleHandler.handler_name,
        dead_letters=SqlAlchemyDeadLetterStore(session_factory),
        max_attempts=settings.event_delivery_attempts,
        retry_backoff_seconds=settings.event_retry_backoff_seconds,
        measure_lag=behind_the_end,
        tracing=tracing,
        instrumentation=instrumentation,
    )
    consumer.start()
    logger.info(
        "events runtime started",
        extra={
            "consumed_topic": ACCOUNT_EVENTS_TOPIC,
            "group": ACCOUNT_EVENTS_CONSUMER_GROUP,
            "published_topic": LEDGER_EVENTS_TOPIC,
        },
    )
    return EventsRuntime(publisher_task, consumer, broker)
