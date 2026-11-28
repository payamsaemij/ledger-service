"""Kafka adapters for the event ports (CONTRACT-C).

Only kafka-python-ng touches the broker, and only from this module. Both
adapters fail soft: a broker outage raises out of ``publish`` (the
publisher counts a failed attempt and retries next cycle) or makes the
consumer thread reconnect with backoff — the process itself never crashes.
"""

import json
import logging
import threading
from collections.abc import Callable, Mapping
from enum import Enum
from typing import Any, Protocol

from kafka import KafkaConsumer, KafkaProducer
from kafka.structs import TopicPartition

logger = logging.getLogger(__name__)

_RETRY_PAUSE_SECONDS = 1.0
_POLL_IDLE_MILLISECONDS = 1000
#: Messages fetched — and handled one by one — per poll.
_POLL_BATCH = 100


class Consumer(Protocol):
    """What the delivery needs from a Kafka consumer (so tests can supply a fake)."""

    def poll(self, timeout_ms: int = 0, max_records: int | None = None) -> dict: ...

    def commit(self) -> None: ...

    def seek(self, partition: TopicPartition, offset: int) -> None: ...

    def close(self, autocommit: bool = True) -> None: ...


class KafkaEventBroker:
    """EventBroker over ``KafkaProducer(acks='all')``, JSON/UTF-8.

    The producer is created lazily on the first publish, so a broker that
    is down at start-up cannot break it; after any failed send the producer
    is discarded and the next publish reconnects.
    """

    def __init__(
        self,
        bootstrap_servers: str,
        *,
        send_timeout_seconds: float = 10.0,
        bootstrap_timeout_seconds: float = 5.0,
    ) -> None:
        self._bootstrap_servers = bootstrap_servers
        self._send_timeout_seconds = send_timeout_seconds
        self._bootstrap_timeout_ms = int(bootstrap_timeout_seconds * 1000)
        self._producer: KafkaProducer | None = None

    def publish(self, topic: str, key: str, envelope: Mapping[str, object]) -> None:
        producer = self._producer_or_create()
        try:
            future = producer.send(
                topic,
                key=key.encode("utf-8"),
                value=json.dumps(dict(envelope)).encode("utf-8"),
            )
            future.get(timeout=self._send_timeout_seconds)
        except Exception:
            # The producer's state is unknowable after a failure: drop it so
            # the next publish reconnects from scratch.
            self.close()
            raise

    def close(self) -> None:
        """Discard the producer; the next publish, if any, reconnects."""
        producer, self._producer = self._producer, None
        if producer is not None:
            try:
                producer.close(timeout=self._bootstrap_timeout_ms / 1000)
            except Exception:  # noqa: BLE001 - closing must never raise
                logger.debug("discarding a broken Kafka producer failed", exc_info=True)

    def _producer_or_create(self):
        if self._producer is None:
            self._producer = KafkaProducer(
                bootstrap_servers=self._bootstrap_servers,
                acks="all",
                max_block_ms=self._bootstrap_timeout_ms,
                api_version_auto_timeout_ms=self._bootstrap_timeout_ms,
            )
        return self._producer


class DeliveryAttempts:
    """Per-message delivery counter: poison after ``max_attempts``."""

    def __init__(self, max_attempts: int = 3) -> None:
        self._max_attempts = max_attempts
        self._attempts: dict[Any, int] = {}

    def record_failure(self, key: Any) -> int:
        """Count one failed delivery; returns its 1-based attempt number."""
        attempts = self._attempts.get(key, 0) + 1
        if attempts >= self._max_attempts:
            self._attempts.pop(key, None)
        else:
            self._attempts[key] = attempts
        return attempts

    def clear(self, key: Any) -> None:
        self._attempts.pop(key, None)


class Outcome(Enum):
    """What a delivery ended in, as the consumer loop sees it."""

    HANDLED = "handled"
    #: The handler failed; the message was seeked back and nothing was committed.
    RETRY = "retry"
    #: A stop was requested while the delivery waited.
    STOP = "stop"


class EventDelivery:
    """Delivers one message at a time to a handler, through a consumer it does not own.

    An offset is committed only AFTER the handler's transaction commits, so
    a crash between effect and commit redelivers (at-least-once). A failing
    handler is retried up to ``max_attempts`` deliveries (seek back, no
    commit); then the message is skipped with an ERROR log — v1 has no
    dead-letter topic, so that log line is the operator's queue. A
    malformed message ends the same way: it fails every time, and is
    reported rather than left to block the partition.
    """

    def __init__(
        self,
        handler: Callable[[Any], None],
        *,
        max_attempts: int = 3,
        retry_pause_seconds: float = _RETRY_PAUSE_SECONDS,
        pause: Callable[[float], bool],
    ) -> None:
        self._handler = handler
        self._max_attempts = max_attempts
        self._retry_pause_seconds = retry_pause_seconds
        #: Waits the given seconds; True when a stop was requested meanwhile.
        self._pause = pause
        self._attempts = DeliveryAttempts(max_attempts=max_attempts)

    def deliver(self, consumer: Consumer, message: Any) -> Outcome:
        """Handle one message and say how it ended."""
        where = f"{message.topic}[{message.partition}]@{message.offset}"
        key = (message.topic, message.partition, message.offset)
        try:
            self._handler(json.loads(message.value.decode("utf-8")))
        except Exception as error:  # noqa: BLE001 - a handler's errors are data to this loop
            attempt = self._attempts.record_failure(key)
            if attempt >= self._max_attempts:
                # Poison (CONTRACT-C): ERROR log + skip; no dead-letter topic in v1.
                logger.error(
                    "poison message on %s: skipped after %d failed deliveries (%s: %s)",
                    where,
                    attempt,
                    type(error).__name__,
                    error,
                )
                consumer.commit()
                return Outcome.HANDLED
            logger.warning(
                "handling %s failed (attempt %d/%d): %s — retrying",
                where,
                attempt,
                self._max_attempts,
                error,
            )
            consumer.seek(TopicPartition(message.topic, message.partition), message.offset)
            if self._pause(self._retry_pause_seconds):
                return Outcome.STOP
            return Outcome.RETRY
        self._attempts.clear(key)
        consumer.commit()
        return Outcome.HANDLED


class EventConsumerThread(threading.Thread):
    """Daemon thread draining one topic into a handler (CONTRACT-C).

    After a failed delivery the rest of the fetched batch is dropped: the
    failed message is the next one the broker gives, so nothing is handled
    ahead of it — and the same consumer goes on giving it; only a failure
    of the consumer itself closes it and reconnects, with exponential
    backoff. ``connect`` builds the consumer; tests inject one that returns
    a fake.
    """

    def __init__(
        self,
        *,
        bootstrap_servers: str,
        group_id: str,
        topic: str,
        handler: Callable[[Any], None],
        max_attempts: int = 3,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 30.0,
        retry_pause_seconds: float = _RETRY_PAUSE_SECONDS,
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
            max_attempts=max_attempts,
            retry_pause_seconds=retry_pause_seconds,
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
                # Offsets were committed after every handled message; a
                # mid-flight message stays uncommitted and is redelivered.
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
