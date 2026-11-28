"""Delivering one message at a time, at least once.

The policy behind the consumer thread, written against the little a
delivery needs from a consumer (``Consumer``) so it can be driven without
a broker:

- An offset is committed only AFTER the handler's transaction committed,
  so a crash between effect and commit redelivers (at-least-once).
- A failing handler is retried up to ``max_attempts`` deliveries (seek
  back, no commit); then the message is skipped with an ERROR log — v1
  has no dead-letter topic, so that log line is the operator's queue. A
  malformed message ends the same way: it fails every time, and is
  reported rather than left to block the partition.
"""

import json
import logging
from collections.abc import Callable
from enum import Enum
from typing import Any, Protocol

from kafka.structs import TopicPartition

logger = logging.getLogger(__name__)

#: How long a failed message waits before its retry.
RETRY_PAUSE_SECONDS = 1.0


class Consumer(Protocol):
    """What the delivery needs from a Kafka consumer (so tests can supply a fake)."""

    def poll(self, timeout_ms: int = 0, max_records: int | None = None) -> dict: ...

    def commit(self) -> None: ...

    def seek(self, partition: TopicPartition, offset: int) -> None: ...

    def close(self, autocommit: bool = True) -> None: ...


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
        retry_pause_seconds: float = RETRY_PAUSE_SECONDS,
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
