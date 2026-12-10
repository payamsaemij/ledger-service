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

Each delivery of a message to its handler is one span, the message's, and
the handling runs inside it, as does what the policy then keeps and says
of a failure: the statements made and the lines written are under it. The
span is in the trace the record's ``traceparent`` names — the trace of the
request that caused the event, in the service that published it — or in a
trace of its own where the record carries none. A failure is on the span by
the class of what raised; what the policy then does with it is as it was.
The span is open from before the record is read: one that is not even JSON
is dead-lettered inside it, and never reaches its handler.

Each delivery is told to the instrumentation as it ends — handled, retried
or dropped — with how long its handling took, from the record being read
until the handler returned or raised (banking-observability,
``docs/standards/metrics.md``).
"""

import json
import logging
import time
from collections.abc import Callable
from enum import Enum
from typing import Any, Protocol

from kafka.structs import TopicPartition

from app.application.ledger.events.envelope import identify
from app.application.ledger.events.ports import DeadLetter, DeadLetterRecorder, Failure
from app.application.ledger.exceptions import UnprocessableEventError, described
from app.infrastructure.instrumentation import DROPPED, HANDLED, RETRIED, Instrumentation
from app.infrastructure.tracing import AMessage, Tracing, handling, trace_parent_in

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
        tracing: Tracing | None = None,
        instrumentation: Instrumentation | None = None,
    ) -> None:
        self._handler = handler
        self._handler_name = handler_name
        self._dead_letters = dead_letters
        #: Makes the span of each delivery; opens nothing where none was given.
        self._tracing = tracing
        self._max_attempts = max_attempts
        self._backoff_seconds = backoff_seconds
        self._max_backoff_seconds = max_backoff_seconds
        #: Waits the given seconds; True when a stop was requested meanwhile.
        self._pause = pause
        #: Told how each delivery ends; ``None`` where nothing is told.
        self._instrumentation = instrumentation
        self._attempts = DeliveryAttempts()

    def deliver(self, consumer: Consumer, message: Any) -> Outcome:
        """Handle one message and say how it ended."""
        key = (message.topic, message.partition, message.offset)
        # One span per delivery, in the trace the record came in, opened before
        # the record is read: one that is not even JSON is dealt with inside
        # it. It is around the handling and around what the policy then keeps
        # and says of a failure, so that every line of the delivery carries its
        # ids — and not around the wait before the next delivery, which is no
        # one's work.
        with handling(
            self._tracing, trace_parent_in(message.headers), message.topic
        ) as message_span:
            began = time.perf_counter()  # with the span: before the record is read
            try:
                event = json.loads(message.value.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as error:
                # It will not be JSON however often it is delivered.
                self._said_by(message_span, error)
                self._counted(message.topic, DROPPED, began)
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
                self._said_by(message_span, error)
                self._counted(message.topic, DROPPED, began)
                return self._dead_letter(
                    consumer,
                    message,
                    described(error),
                    failure=Failure.UNPROCESSABLE,
                    attempts=self._attempts.failed_so_far(key) + 1,
                    event=event,
                )
            except Exception as error:  # noqa: BLE001 - a handler's errors are data to this loop
                self._said_by(message_span, error)
                attempt = self._attempts.record_failure(key)
                self._counted(
                    message.topic, DROPPED if attempt >= self._max_attempts else RETRIED, began
                )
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
            else:
                self._counted(message.topic, HANDLED, began)
                self._attempts.clear(key)
                consumer.commit()
                return Outcome.HANDLED
        consumer.seek(TopicPartition(message.topic, message.partition), message.offset)
        if self._pause(wait):
            return Outcome.STOP
        return Outcome.RETRY

    def _counted(self, topic: str, outcome: str, began: float) -> None:
        """Tell the instrumentation how a delivery ended, and how long its handling took.

        Told where the outcome becomes known — the handler returned, or it
        raised — so that the time is the handling's: not the keeping of a dead
        letter, and not the wait before the next delivery.
        """
        if self._instrumentation is not None:
            self._instrumentation.delivery_ended(topic, outcome, time.perf_counter() - began)

    @staticmethod
    def _said_by(message_span: AMessage | None, error: Exception) -> None:
        """The span says the failure by the class of what raised.

        The policy deals with a handler's failure here, inside the handling,
        where the span is the current one: nothing passes through
        ``handling`` that would say it for the delivery.
        """
        if message_span is not None:
            message_span.failed(error)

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
