"""Delivering one message at a time, at least once — and keeping what cannot be delivered.

The policy behind the consumer thread, written against the little a
delivery needs from a consumer (``Consumer``) so it can be driven without
a broker:

- An offset is committed only AFTER the handler's transaction committed,
  so a crash between effect and commit redelivers (at-least-once).
- A failure the event itself is at fault for (``UnprocessableEventError``)
  is never retried: delivering it again cannot help. Any other failure may
  pass — the database is down, say — and is retried, waiting a little
  longer each time, up to ``max_attempts`` deliveries.
- When the ledger gives up on a message, for either reason, the message is
  DEAD-LETTERED: kept whole in the ledger's own store, with why, before
  the offset is committed. Nothing is lost by being skipped, and nothing
  blocks the partition; a replay hands it back once its cause is fixed.

A dead letter is committed before its offset. If keeping it fails, the
offset stays uncommitted and the broker delivers the message again.
"""

import json
import logging
from collections.abc import Callable
from enum import Enum
from typing import Any, Protocol

from kafka.structs import TopicPartition

from app.application.ledger.events.envelope import identify
from app.application.ledger.events.ports import DeadLetter, DeadLetterRecorder, Failure
from app.application.ledger.exceptions import UnprocessableEventError, described

logger = logging.getLogger(__name__)

#: Deliveries one message gets before the ledger gives up on it.
MAX_ATTEMPTS = 6
#: How long the ledger waits before the second delivery of a failed message;
#: the wait doubles with every attempt.
BACKOFF_SECONDS = 1.0
#: The wait never grows past this, however many attempts there are.
MAX_BACKOFF_SECONDS = 30.0


class Consumer(Protocol):
    """What the delivery needs from a Kafka consumer (so tests can supply a fake)."""

    def poll(self, timeout_ms: int = 0, max_records: int | None = None) -> dict: ...

    def commit(self) -> None: ...

    def seek(self, partition: TopicPartition, offset: int) -> None: ...

    def close(self, autocommit: bool = True) -> None: ...


class DeliveryAttempts:
    """How many deliveries of each message have failed so far."""

    def __init__(self) -> None:
        self._failed: dict[Any, int] = {}

    def failed_so_far(self, key: Any) -> int:
        return self._failed.get(key, 0)

    def record_failure(self, key: Any) -> int:
        """Count one failed delivery; returns how many have failed so far."""
        attempts = self._failed.get(key, 0) + 1
        self._failed[key] = attempts
        return attempts

    def clear(self, key: Any) -> None:
        self._failed.pop(key, None)


class Outcome(Enum):
    """What a delivery ended in, as the consumer loop sees it."""

    HANDLED = "handled"
    #: The handler failed; the message was seeked back and nothing is committed.
    RETRY = "retry"
    #: A stop was requested while the delivery waited.
    STOP = "stop"
    #: The ledger gave up on the message: it is dead-lettered and its offset committed.
    DEAD_LETTERED = "dead-lettered"


class EventDelivery:
    """Delivers one message at a time to a handler, through a consumer it does not own."""

    def __init__(
        self,
        handler: Callable[[Any], None],
        *,
        handler_name: str,
        dead_letters: DeadLetterRecorder,
        max_attempts: int = MAX_ATTEMPTS,
        backoff_seconds: float = BACKOFF_SECONDS,
        max_backoff_seconds: float = MAX_BACKOFF_SECONDS,
        pause: Callable[[float], bool],
    ) -> None:
        self._handler = handler
        self._handler_name = handler_name
        self._dead_letters = dead_letters
        self._max_attempts = max_attempts
        self._backoff_seconds = backoff_seconds
        self._max_backoff_seconds = max_backoff_seconds
        #: Waits the given seconds; True when a stop was requested meanwhile.
        self._pause = pause
        self._attempts = DeliveryAttempts()

    def deliver(self, consumer: Consumer, message: Any) -> Outcome:
        """Handle one message and say how it ended."""
        key = (message.topic, message.partition, message.offset)
        try:
            event = json.loads(message.value.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            # It will not be JSON however often it is delivered.
            return self._dead_letter(
                consumer,
                message,
                described(error),
                failure=Failure.UNPROCESSABLE,
                attempts=self._attempts.failed_so_far(key) + 1,
                event=None,
            )
        try:
            self._handler(event)
        except UnprocessableEventError as error:
            # The event can never be applied as it is: delivering it again cannot help.
            return self._dead_letter(
                consumer,
                message,
                described(error),
                failure=Failure.UNPROCESSABLE,
                attempts=self._attempts.failed_so_far(key) + 1,
                event=event,
            )
        except Exception as error:  # noqa: BLE001 - a handler's errors are data to this loop
            attempt = self._attempts.record_failure(key)
            if attempt >= self._max_attempts:
                return self._dead_letter(
                    consumer,
                    message,
                    described(error),
                    failure=Failure.RETRIES_EXHAUSTED,
                    attempts=attempt,
                    event=event,
                )
            wait = min(self._backoff_seconds * 2 ** (attempt - 1), self._max_backoff_seconds)
            logger.warning(
                "event handler failed; the message is delivered again",
                extra=_where(
                    message,
                    deliveries=attempt,
                    max_deliveries=self._max_attempts,
                    retry_in_ms=round(wait * 1000),
                ),
                exc_info=error,
            )
            consumer.seek(TopicPartition(message.topic, message.partition), message.offset)
            if self._pause(wait):
                return Outcome.STOP
            return Outcome.RETRY
        self._attempts.clear(key)
        consumer.commit()
        return Outcome.HANDLED

    def _dead_letter(
        self,
        consumer: Consumer,
        message: Any,
        reason: str,
        *,
        failure: Failure,
        attempts: int,
        event: object,
    ) -> Outcome:
        """Keep the message whole; then — only once it is kept — let the partition move on."""
        identity = identify(event)
        kept = self._dead_letters.record(
            DeadLetter(
                event_id=identity.event_id,
                topic=message.topic,
                partition=message.partition,
                offset=message.offset,
                key=_text_of(message.key),
                value=_text_of(message.value),
                handler_name=self._handler_name,
                event_type=identity.event_type,
                schema_version=identity.schema_version,
                failure=failure,
                reason=reason,
                attempts=attempts,
            )
        )
        said = _where(message, deliveries=attempts, failure=failure.value, reason=reason)
        if kept:
            logger.error("a message is kept as a dead letter until it is replayed", extra=said)
        else:
            logger.warning("a message is dead-lettered already; it is moved past", extra=said)
        self._attempts.clear((message.topic, message.partition, message.offset))
        consumer.commit()
        return Outcome.DEAD_LETTERED



def _where(message: Any, **fields: object) -> dict[str, object]:
    """The fields that find a message in its topic."""
    return {"topic": message.topic, "partition": message.partition, "offset": message.offset, **fields}


def _text_of(raw: bytes | None) -> str | None:
    """A message's bytes as text; what is not UTF-8 stays visible as escapes."""
    return None if raw is None else raw.decode("utf-8", "backslashreplace")
