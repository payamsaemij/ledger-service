"""The consumer thread: what stands between a topic and the delivery policy.

A daemon thread that connects to the broker, hands everything its consumer
gives to ``EventDelivery`` one message at a time, and reconnects with
exponential backoff whenever the broker fails. A broker outage therefore
never crashes the process; it only delays the events. What the delivery
does with a message — handle it, retry it, dead-letter it — is
``delivery``'s business. ``connect`` builds the consumer, and tests inject
one that returns a fake.
"""

import logging
import threading
from collections.abc import Callable
from typing import Any

from kafka import KafkaConsumer

from app.application.ledger.events.ports import DeadLetterRecorder
from app.infrastructure.events.delivery import (
    BACKOFF_SECONDS,
    MAX_ATTEMPTS,
    MAX_BACKOFF_SECONDS,
    Consumer,
    EventDelivery,
    Outcome,
)

logger = logging.getLogger(__name__)

_POLL_IDLE_MILLISECONDS = 1000
_POLL_BATCH = 100


class EventConsumerThread(threading.Thread):
    """Daemon thread draining one topic into a handler (CONTRACT-C).

    After a failed delivery the rest of the fetched batch is dropped: the
    failed message is the next one the broker gives, so nothing is handled
    ahead of it — and the same consumer goes on giving it; only a failure
    of the consumer itself closes it and reconnects, with exponential
    backoff. A message the delivery gives up on is dead-lettered by it,
    into ``dead_letters``, and the loop moves on to the next.
    """

    def __init__(
        self,
        *,
        bootstrap_servers: str,
        group_id: str,
        topic: str,
        handler: Callable[[Any], None],
        handler_name: str,
        dead_letters: DeadLetterRecorder,
        max_attempts: int = MAX_ATTEMPTS,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 30.0,
        retry_backoff_seconds: float = BACKOFF_SECONDS,
        retry_max_backoff_seconds: float = MAX_BACKOFF_SECONDS,
        connect: Callable[[], Consumer] | None = None,
    ) -> None:
        super().__init__(name=f"events-consumer-{group_id}", daemon=True)
        self._bootstrap_servers = bootstrap_servers
        self._group_id = group_id
        self._topic = topic
        self._max_attempts = max_attempts
        self._base_backoff = base_backoff_seconds
        self._max_backoff = max_backoff_seconds
        self._stop_event = threading.Event()
        self._delivery = EventDelivery(
            handler,
            handler_name=handler_name,
            dead_letters=dead_letters,
            max_attempts=max_attempts,
            backoff_seconds=retry_backoff_seconds,
            max_backoff_seconds=retry_max_backoff_seconds,
            pause=self._stop_event.wait,
        )
        self._connect = connect or self._kafka_consumer

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        backoff = self._base_backoff
        while not self._stop_event.is_set():
            try:
                consumer = self._connect()
            except Exception as error:  # noqa: BLE001 - an outage must not crash the thread
                logger.warning("kafka consumer connect failed (%s); retrying in %.1fs", error, backoff)
                if self._stop_event.wait(backoff):
                    return
                backoff = min(backoff * 2, self._max_backoff)
                continue

            backoff = self._base_backoff
            try:
                self._drain(consumer)
            except Exception as error:  # noqa: BLE001 - an outage must not crash the thread
                logger.warning("kafka consumer loop failed (%s); reconnecting in %.1fs", error, backoff)
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2, self._max_backoff)
            finally:
                # Offsets were committed after every handled or dead-lettered
                # message; a mid-flight one stays uncommitted and is redelivered.
                try:
                    consumer.close(autocommit=False)
                except Exception:  # noqa: BLE001 - closing must never raise
                    logger.debug("closing the kafka consumer failed", exc_info=True)

    def _drain(self, consumer: Consumer) -> None:
        """Handle what the topic gives until a stop is requested.

        Raises whatever the consumer raises, which is what makes the caller
        close it and reconnect. A failed delivery keeps the same consumer:
        the message was seeked back, so it is the next one this consumer
        gives, and the rest of the fetched batch is left for after it.
        """
        while not self._stop_event.is_set():
            # Manual poll (not the blocking iterator) so an idle topic never
            # forces a reconnect or a group rejoin.
            records = consumer.poll(timeout_ms=_POLL_IDLE_MILLISECONDS, max_records=_POLL_BATCH)
            retrying = False
            for messages in records.values():
                for message in messages:
                    if self._stop_event.is_set():
                        return
                    if self._delivery.deliver(consumer, message) is Outcome.RETRY:
                        retrying = True
                        break
                if retrying:
                    break

    def _kafka_consumer(self) -> Consumer:
        return KafkaConsumer(
            self._topic,
            bootstrap_servers=self._bootstrap_servers,
            group_id=self._group_id,
            enable_auto_commit=False,
            # A fresh group replays what the topic still holds; the inbox
            # makes that safe, and it provisions accounts opened while the
            # ledger was not listening.
            auto_offset_reset="earliest",
            api_version_auto_timeout_ms=2000,
        )
