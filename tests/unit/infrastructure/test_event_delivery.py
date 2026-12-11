"""EventDelivery — when an offset is committed, retried or given up on.

The policy behind the consumer thread, driven with a fake consumer and a
fake store: what is committed and when, how long a failing message waits
for its next delivery, and what is kept of a message the ledger gives up
on. And the span each delivery is: in the trace the record came in, in
error where the handling failed, around all that is said and kept of it, and
changing nothing of the policy. And what each delivery tells the
instrumentation: how it ended, and how long its handling took
(banking-observability, ``docs/standards/metrics.md``). PostgreSQL and the
broker are covered by the integration suites.
"""

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID

import pytest
from prometheus_client import generate_latest

from app.application.ledger.events.ports import DeadLetter, Failure
from app.application.ledger.exceptions import ConflictingAccountEventError, UnprocessableEventError
from app.infrastructure.events import delivery as delivery_module
from app.infrastructure.events.delivery import EventDelivery, Outcome
from app.infrastructure.instrumentation import DROPPED, HANDLED, RETRIED, Instrumentation
from app.infrastructure.logging import span_open
from app.infrastructure.tracing import (
    ERROR_TYPE,
    MESSAGING_DESTINATION,
    MESSAGING_OPERATION,
    MESSAGING_SYSTEM,
)
from tests.support.events import A_CALLERS_SPAN, A_TRACE, A_TRACE_PARENT, DeadLetters
from tests.support.metrics import sample, samples
from tests.support.tracing import CONSUMER, ERROR, Kept, assert_beside_the_standard

HANDLER = "ledger.account-lifecycle"
MAX_ATTEMPTS = 6


class FakeConsumer:
    def __init__(self) -> None:
        self.commits = 0
        self.sought: list[int] = []

    def commit(self) -> None:
        self.commits += 1

    def seek(self, partition, offset: int) -> None:
        self.sought.append(offset)


def _failing(error: Exception):
    """A handler that fails every delivery with the same error."""

    def handler(message) -> None:
        raise error

    return handler


def _message(
    offset: int,
    value: bytes = b'{"n": 1}',
    key: bytes | None = None,
    headers: list[tuple[str, bytes]] | None = None,
) -> SimpleNamespace:
    """A record as the Kafka client gives one: with no header unless said."""
    return SimpleNamespace(
        topic="account.events.v1",
        partition=0,
        offset=offset,
        key=key,
        value=value,
        headers=[] if headers is None else headers,
    )


def _in_a_trace(offset: int) -> SimpleNamespace:
    """A record that carries the trace its event was recorded in."""
    return _message(offset, headers=[("traceparent", A_TRACE_PARENT.encode())])


def _delivery(
    handler,
    pauses: list,
    *,
    stop_during_pause: bool = False,
    dead_letters=None,
    max_attempts: int = MAX_ATTEMPTS,
    backoff_seconds: float = 1.0,
    tracing=None,
    instrumentation: Instrumentation | None = None,
) -> EventDelivery:
    def pause(seconds: float) -> bool:
        pauses.append(seconds)
        return stop_during_pause

    return EventDelivery(
        handler,
        handler_name=HANDLER,
        dead_letters=dead_letters if dead_letters is not None else DeadLetters(),
        max_attempts=max_attempts,
        backoff_seconds=backoff_seconds,
        pause=pause,
        tracing=tracing,
        instrumentation=instrumentation,
    )


def test_a_handled_message_is_committed() -> None:
    handled, consumer = [], FakeConsumer()

    outcome = _delivery(handled.append, []).deliver(consumer, _message(7))

    assert outcome is Outcome.HANDLED
    assert handled == [{"n": 1}]
    assert (consumer.commits, consumer.sought) == (1, [])


def test_a_failed_delivery_is_seeked_back_and_nothing_is_committed() -> None:
    attempts, consumer, pauses, dead_letters = [], FakeConsumer(), [], DeadLetters()

    def handler(message) -> None:
        attempts.append(message)
        raise RuntimeError("database connection lost")

    outcome = _delivery(handler, pauses, dead_letters=dead_letters).deliver(consumer, _message(7))

    assert outcome is Outcome.RETRY
    assert len(attempts) == 1
    assert (consumer.commits, consumer.sought, pauses, dead_letters.kept) == (0, [7], [1.0], [])


def test_a_message_that_fails_once_is_handled_on_its_retry() -> None:
    attempts, consumer = [], FakeConsumer()

    def handler(message) -> None:
        attempts.append(message)
        if len(attempts) == 1:
            raise RuntimeError("database connection lost")

    delivery = _delivery(handler, [])
    first = delivery.deliver(consumer, _message(7))
    second = delivery.deliver(consumer, _message(7))

    assert (first, second) == (Outcome.RETRY, Outcome.HANDLED)
    assert len(attempts) == 2
    assert consumer.commits == 1


def test_each_retry_waits_longer_than_the_one_before_it() -> None:
    """A passing failure is given time to pass; the ledger does not hammer what is down."""
    pauses, consumer, dead_letters = [], FakeConsumer(), DeadLetters()
    delivery = _delivery(_failing(RuntimeError("down")), pauses, dead_letters=dead_letters)

    outcomes = [delivery.deliver(consumer, _message(7)) for _ in range(MAX_ATTEMPTS)]

    assert outcomes == [Outcome.RETRY] * (MAX_ATTEMPTS - 1) + [Outcome.DEAD_LETTERED]
    assert pauses == [1.0, 2.0, 4.0, 8.0, 16.0]
    assert len(dead_letters.kept) == 1


def test_the_wait_never_grows_past_its_cap() -> None:
    pauses, consumer = [], FakeConsumer()
    delivery = _delivery(
        _failing(RuntimeError("down")), pauses, backoff_seconds=20.0
    )

    [delivery.deliver(consumer, _message(7)) for _ in range(MAX_ATTEMPTS)]

    assert pauses == [20.0, 30.0, 30.0, 30.0, 30.0]


def test_a_message_that_keeps_failing_is_dead_lettered_after_the_last_attempt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nothing blocks the partition forever — and nothing is lost: the message is kept."""
    attempts, consumer, pauses, dead_letters = [], FakeConsumer(), [], DeadLetters()

    def handler(message) -> None:
        attempts.append(message)
        raise ConnectionError("database connection lost")

    delivery = _delivery(handler, pauses, dead_letters=dead_letters)
    with caplog.at_level(logging.ERROR, logger="app.infrastructure.events.delivery"):
        outcomes = [delivery.deliver(consumer, _message(7)) for _ in range(MAX_ATTEMPTS)]

    assert outcomes == [Outcome.RETRY] * (MAX_ATTEMPTS - 1) + [Outcome.DEAD_LETTERED]
    assert len(attempts) == MAX_ATTEMPTS
    assert (consumer.commits, consumer.sought) == (1, [7] * (MAX_ATTEMPTS - 1))
    (kept,) = dead_letters.kept
    assert (kept.failure, kept.attempts, kept.reason) == (
        Failure.RETRIES_EXHAUSTED,
        MAX_ATTEMPTS,
        "ConnectionError: database connection lost",
    )
    # One line, saying where the message is, how often it was delivered and why it is kept.
    (line,) = caplog.records
    assert line.getMessage() == "a message is kept as a dead letter until it is replayed"
    assert (line.topic, line.partition, line.offset) == ("account.events.v1", 0, 7)
    assert (line.deliveries, line.failure) == (MAX_ATTEMPTS, "RETRIES_EXHAUSTED")
    assert line.reason == "ConnectionError: database connection lost"


def test_what_is_kept_is_the_message_whole_and_where_it_came_from() -> None:
    dead_letters, consumer = DeadLetters(), FakeConsumer()
    event_id = "6f1c2a3e-9b4d-4c5e-8f7a-0123456789ab"
    value = json.dumps(
        {"event_id": event_id, "event_type": "account.opened", "schema_version": 2, "payload": {}}
    ).encode("utf-8")
    delivery = _delivery(_failing(UnprocessableEventError("no")), [], dead_letters=dead_letters)

    delivery.deliver(consumer, _message(7, value, key=b"a-key"))

    (kept,) = dead_letters.kept
    assert (kept.event_id, kept.event_type, kept.schema_version) == (
        UUID(event_id),
        "account.opened",
        2,
    )
    assert (kept.topic, kept.partition, kept.offset, kept.key) == ("account.events.v1", 0, 7, "a-key")
    assert kept.value == value.decode("utf-8")  # exactly as it arrived
    assert (kept.handler_name, kept.failure, kept.attempts, kept.reason) == (
        HANDLER,
        Failure.UNPROCESSABLE,
        1,
        "UnprocessableEventError: no",
    )


def test_an_event_the_ledger_can_never_process_is_dead_lettered_at_once() -> None:
    """Delivering it again cannot help: it is not retried, not even once."""
    attempts, consumer, pauses, dead_letters = [], FakeConsumer(), [], DeadLetters()

    def handler(message) -> None:
        attempts.append(message)
        raise ConflictingAccountEventError("contradicts the ledger")

    outcome = _delivery(handler, pauses, dead_letters=dead_letters).deliver(consumer, _message(7))

    assert outcome is Outcome.DEAD_LETTERED
    assert (len(attempts), consumer.commits, consumer.sought, pauses) == (1, 1, [], [])
    assert (dead_letters.kept[0].failure, dead_letters.kept[0].attempts) == (Failure.UNPROCESSABLE, 1)


def test_an_event_that_failed_a_few_times_and_then_proved_unprocessable_counts_them_all() -> None:
    attempts, dead_letters = [], DeadLetters()

    def handler(message) -> None:
        attempts.append(message)
        if len(attempts) < 3:
            raise RuntimeError("down")
        raise UnprocessableEventError("it can never be applied")

    delivery = _delivery(handler, [], dead_letters=dead_letters)
    for _ in range(3):
        outcome = delivery.deliver(FakeConsumer(), _message(7))

    assert outcome is Outcome.DEAD_LETTERED
    assert dead_letters.kept[0].attempts == 3


@pytest.mark.parametrize(
    "value",
    [b"not json", b"", b"{", b'{"event_id": }', b"\xff\xfe not utf-8"],
    ids=["not json", "empty", "a lone brace", "a broken field", "not utf-8"],
)
def test_a_message_that_is_not_even_json_is_dead_lettered_at_once(value: bytes) -> None:
    """It will not be JSON however often it is delivered: the handler is never bothered with it."""
    handled, consumer, dead_letters = [], FakeConsumer(), DeadLetters()

    outcome = _delivery(handled.append, [], dead_letters=dead_letters).deliver(consumer, _message(3, value))

    assert outcome is Outcome.DEAD_LETTERED
    assert (handled, consumer.commits, consumer.sought) == ([], 1, [])
    (kept,) = dead_letters.kept
    assert (kept.event_id, kept.event_type, kept.schema_version) == (None, None, None)
    assert (kept.failure, kept.attempts) == (Failure.UNPROCESSABLE, 1)
    assert kept.reason.startswith(("JSONDecodeError:", "UnicodeDecodeError:"))


@pytest.mark.parametrize(
    "value",
    [b"not json", b"", b"{", b'{"event_id": }', b"\xff\xfe not utf-8"],
    ids=["not json", "empty", "a lone brace", "a broken field", "not utf-8"],
)
def test_a_message_that_is_not_even_json_is_dealt_with_inside_a_span_that_says_why(
    value: bytes,
) -> None:
    """The span is open from before the record is read: the dead letter of such a
    message is kept inside it, and names the trace the record came in."""
    kept = Kept()
    kept_at = []

    class NotingLetters(DeadLetters):
        def record(self, dead_letter: DeadLetter) -> bool:
            kept_at.append(span_open())
            return super().record(dead_letter)

    letters = NotingLetters()
    delivery = _delivery(
        _failing(AssertionError("never called")), [], dead_letters=letters, tracing=kept.tracing
    )

    outcome = delivery.deliver(
        FakeConsumer(), _message(3, value, headers=[("traceparent", A_TRACE_PARENT.encode())])
    )

    (message,) = kept.spans
    assert outcome is Outcome.DEAD_LETTERED
    assert (message["name"], message["trace_id"], message["parent_span_id"]) == (
        "process account.events.v1",
        A_TRACE,
        A_CALLERS_SPAN,
    )
    assert (message["status"], message["attributes"][ERROR_TYPE]) == (
        ERROR,
        letters.kept[0].reason.split(":", 1)[0],
    )
    assert kept_at == [(A_TRACE, message["span_id"])]
    assert_beside_the_standard(kept.spans)


def test_what_a_kept_message_says_it_is_believed_only_as_far_as_its_shape_goes() -> None:
    dead_letters, consumer = DeadLetters(), FakeConsumer()
    claimed = {"event_id": "not a uuid", "event_type": "a" * 100, "schema_version": "2"}
    delivery = _delivery(_failing(UnprocessableEventError("no")), [], dead_letters=dead_letters)

    delivery.deliver(consumer, _message(7, json.dumps(claimed).encode("utf-8")))

    (kept,) = dead_letters.kept
    assert (kept.event_id, kept.event_type, kept.schema_version) == (None, "a" * 64, None)


def test_a_message_that_is_kept_already_is_committed_and_not_kept_twice(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Delivered again after its dead letter was committed: there is nothing to do."""
    consumer, dead_letters = FakeConsumer(), DeadLetters(keeps=False)
    delivery = _delivery(_failing(UnprocessableEventError("no")), [], dead_letters=dead_letters)

    with caplog.at_level(logging.WARNING, logger="app.infrastructure.events.delivery"):
        outcome = delivery.deliver(consumer, _message(7))

    assert (outcome, consumer.commits) == (Outcome.DEAD_LETTERED, 1)
    (line,) = caplog.records
    assert line.getMessage() == "a message is dead-lettered already; it is moved past"
    assert (line.offset, line.deliveries, line.failure) == (7, 1, "UNPROCESSABLE")


def test_a_message_that_cannot_be_kept_does_not_have_its_offset_committed() -> None:
    """The store is down: the message stays with the broker, which delivers it again."""

    class Closed(DeadLetters):
        def record(self, dead_letter: DeadLetter) -> bool:
            raise ConnectionError("the database is down")

    consumer = FakeConsumer()
    delivery = _delivery(_failing(UnprocessableEventError("no")), [], dead_letters=Closed())

    with pytest.raises(ConnectionError, match="the database is down"):
        delivery.deliver(consumer, _message(7))

    assert (consumer.commits, consumer.sought) == (0, [])


def test_a_stop_during_the_retry_pause_is_reported() -> None:
    def handler(message) -> None:
        raise RuntimeError("boom")

    delivery = _delivery(handler, [], stop_during_pause=True)

    assert delivery.deliver(FakeConsumer(), _message(1)) is Outcome.STOP


def test_attempts_are_counted_per_message() -> None:
    """One message's failures must not make the next one give up sooner."""
    handled, consumer, dead_letters = [], FakeConsumer(), DeadLetters()

    def handler(message) -> None:
        handled.append(message["n"])
        if message["n"] == "a":
            raise RuntimeError("a keeps failing")

    delivery = _delivery(handler, [], dead_letters=dead_letters, max_attempts=3)
    a = lambda: delivery.deliver(consumer, _message(1, b'{"n": "a"}'))  # noqa: E731
    assert (a(), a()) == (Outcome.RETRY, Outcome.RETRY)
    assert delivery.deliver(consumer, _message(2, b'{"n": "b"}')) is Outcome.HANDLED
    assert a() is Outcome.DEAD_LETTERED  # a's third failed delivery: kept, and the offset moves on

    assert handled == ["a", "a", "b", "a"]
    assert consumer.commits == 2  # b, and a's dead letter
    assert [kept.offset for kept in dead_letters.kept] == [1]


def test_a_handled_message_starts_with_a_clean_slate_if_it_ever_comes_back() -> None:
    """A crash after the effect but before the offset was committed
    redelivers a message: its earlier failures no longer count against it."""
    attempts, consumer = [], FakeConsumer()

    def handler(message) -> None:
        attempts.append(1)
        if len(attempts) >= 2:
            raise RuntimeError("fails once it is redelivered")

    delivery = _delivery(handler, [], max_attempts=3)
    assert delivery.deliver(consumer, _message(5)) is Outcome.HANDLED
    assert delivery.deliver(consumer, _message(5)) is Outcome.RETRY
    assert delivery.deliver(consumer, _message(5)) is Outcome.RETRY
    assert delivery.deliver(consumer, _message(5)) is Outcome.DEAD_LETTERED

    assert len(attempts) == 4


# --- the span of a delivery ---


@contextmanager
def said_in() -> Iterator[list]:
    """What span was open each time the delivery wrote one of its own lines."""
    open_when_said: list = []

    class Where(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            open_when_said.append(span_open())
            return True

    the_logger, where = logging.getLogger("app.infrastructure.events.delivery"), Where()
    the_logger.addFilter(where)
    try:
        yield open_when_said
    finally:
        the_logger.removeFilter(where)


def test_a_message_is_handled_in_the_trace_its_record_came_in() -> None:
    kept, inside, consumer = Kept(), [], FakeConsumer()
    delivery = _delivery(lambda event: inside.append(span_open()), [], tracing=kept.tracing)

    outcome = delivery.deliver(consumer, _in_a_trace(7))

    (message,) = kept.spans
    assert outcome is Outcome.HANDLED
    assert (message["name"], message["kind"]) == ("process account.events.v1", CONSUMER)
    assert (message["trace_id"], message["parent_span_id"]) == (A_TRACE, A_CALLERS_SPAN)
    assert message["attributes"] == {
        MESSAGING_SYSTEM: "kafka",
        MESSAGING_DESTINATION: "account.events.v1",
        MESSAGING_OPERATION: "process",
    }
    # The handling ran inside it: a line or a statement of the handling carries its ids.
    assert inside == [(message["trace_id"], message["span_id"])]
    assert span_open() is None
    # Which message it was — its offset, its key, what it said — is on no span.
    assert "7" not in str(message["attributes"])
    assert (consumer.commits, consumer.sought) == (1, [])
    assert_beside_the_standard(kept.spans)


def test_a_handler_that_fails_leaves_the_message_s_span_in_error_and_the_policy_as_it_was() -> None:
    kept, consumer, pauses = Kept(), FakeConsumer(), []
    delivery = _delivery(
        _failing(ConnectionError("database connection lost")), pauses, tracing=kept.tracing
    )

    outcome = delivery.deliver(consumer, _in_a_trace(7))

    (message,) = kept.spans
    assert outcome is Outcome.RETRY
    assert (consumer.commits, consumer.sought, pauses) == (0, [7], [1.0])
    assert message["attributes"][ERROR_TYPE] == "ConnectionError"
    assert (message["status"], message["description"], message["events"]) == (ERROR, None, 0)
    assert span_open() is None


def test_each_delivery_of_a_message_is_a_span_of_its_own_under_the_one_trace() -> None:
    """The first delivery failed and was seeked back; the second took. Both are read
    under the request that caused the event."""
    kept, consumer, dead_letters = Kept(), FakeConsumer(), DeadLetters()
    delivery = _delivery(
        _failing(RuntimeError("down")),
        [],
        dead_letters=dead_letters,
        max_attempts=2,
        tracing=kept.tracing,
    )
    record = _in_a_trace(7)

    (first_delivery, second_delivery) = (
        delivery.deliver(consumer, record),
        delivery.deliver(consumer, record),
    )

    first, second = kept.spans  # in the order they ended
    assert (first_delivery, second_delivery) == (Outcome.RETRY, Outcome.DEAD_LETTERED)
    # Given up on the second: kept, and moved past.
    assert (len(dead_letters.kept), consumer.commits) == (1, 1)
    assert [span["name"] for span in (first, second)] == ["process account.events.v1"] * 2
    assert [(span["trace_id"], span["parent_span_id"]) for span in (first, second)] == [
        (A_TRACE, A_CALLERS_SPAN)
    ] * 2
    assert first["span_id"] != second["span_id"]
    assert [span["status"] for span in (first, second)] == [ERROR, ERROR]


def test_a_message_given_up_on_keeps_its_dead_letter_as_before_and_its_span_in_the_trace() -> None:
    """What is kept of a dead letter is kept as before: the span changes nothing of it."""
    kept, dead_letters, consumer = Kept(), DeadLetters(), FakeConsumer()
    delivery = _delivery(
        _failing(UnprocessableEventError("no")), [], dead_letters=dead_letters, tracing=kept.tracing
    )

    outcome = delivery.deliver(consumer, _in_a_trace(7))

    (kept_message,) = dead_letters.kept
    (message,) = kept.spans
    assert outcome is Outcome.DEAD_LETTERED
    assert (kept_message.offset, kept_message.failure, kept_message.reason) == (
        7,
        Failure.UNPROCESSABLE,
        "UnprocessableEventError: no",
    )
    assert (message["trace_id"], message["attributes"][ERROR_TYPE]) == (
        A_TRACE,
        "UnprocessableEventError",
    )


def test_what_the_policy_says_of_a_failed_delivery_is_written_inside_the_message_s_span() -> None:
    """The line that says a message failed carries the trace it came in. The
    wait before the next delivery is no one's work: the span is closed first."""
    kept, sought_at = Kept(), []

    class NotingConsumer(FakeConsumer):
        def seek(self, partition, offset: int) -> None:
            sought_at.append(span_open())
            super().seek(partition, offset)

    with said_in() as open_when_said:
        outcome = _delivery(_failing(RuntimeError("down")), [], tracing=kept.tracing).deliver(
            NotingConsumer(), _in_a_trace(7)
        )

    (message,) = kept.spans
    assert outcome is Outcome.RETRY
    assert open_when_said == [(message["trace_id"], message["span_id"])]
    assert sought_at == [None]


def test_what_the_policy_keeps_of_a_given_up_message_is_kept_inside_its_span() -> None:
    """The dead letter is written under the message's span, and its line carries the trace."""
    kept = Kept()
    kept_at = []

    class NotingLetters(DeadLetters):
        def record(self, dead_letter: DeadLetter) -> bool:
            kept_at.append(span_open())
            return super().record(dead_letter)

    with said_in() as open_when_said:
        outcome = _delivery(
            _failing(UnprocessableEventError("no")),
            [],
            dead_letters=NotingLetters(),
            tracing=kept.tracing,
        ).deliver(FakeConsumer(), _in_a_trace(7))

    (message,) = kept.spans
    assert outcome is Outcome.DEAD_LETTERED
    assert kept_at == open_when_said == [(message["trace_id"], message["span_id"])]


@pytest.mark.parametrize("headers", [[], None, [("traceparent", b"junk")], [("x-kafka", b"y")]])
def test_a_record_that_came_with_no_context_is_handled_in_a_trace_of_its_own(headers) -> None:
    kept, consumer = Kept(), FakeConsumer()
    delivery = _delivery(lambda event: None, [], tracing=kept.tracing)

    outcome = delivery.deliver(consumer, _message(7, headers=headers))

    (message,) = kept.spans
    assert outcome is Outcome.HANDLED
    assert (message["name"], message["parent_span_id"]) == ("process account.events.v1", "")


def test_where_no_tracing_is_given_the_handling_runs_with_nothing_open() -> None:
    inside, consumer = [], FakeConsumer()
    delivery = _delivery(lambda event: inside.append(span_open()), [])

    assert delivery.deliver(consumer, _in_a_trace(7)) is Outcome.HANDLED

    assert inside == [None]


# --- what it tells the instrumentation ---


def _told(instrumentation: Instrumentation) -> dict[str, tuple[float | None, float | None]]:
    """What was told of deliveries of ``account.events.v1``: for each outcome, how many, and how many were timed.

    A timed count is the sample of the histogram that carries the outcome's labels alone.
    """
    body = generate_latest(instrumentation.registry).decode()
    timed = {
        labels["outcome"]: value
        for name, labels, value in samples(body)
        if name == "kafka_consumer_processing_duration_seconds"
        and set(labels) == {"topic", "outcome"}
    }
    return {
        outcome: (
            sample(body, "kafka_consumer_deliveries", topic="account.events.v1", outcome=outcome),
            timed.get(outcome),
        )
        for outcome in (HANDLED, RETRIED, DROPPED)
    }


def test_each_delivery_is_told_by_how_it_ended() -> None:
    instrumentation = Instrumentation()
    attempts = []

    def handler(message) -> None:
        attempts.append(message["n"])
        if message["n"] == 1:  # the first message fails every time it is delivered
            raise RuntimeError("the database is away")

    delivery = _delivery(handler, [], instrumentation=instrumentation, max_attempts=3)
    first, consumer = _message(1), FakeConsumer()

    assert delivery.deliver(consumer, first) is Outcome.RETRY
    assert delivery.deliver(consumer, first) is Outcome.RETRY
    assert delivery.deliver(consumer, first) is Outcome.DEAD_LETTERED
    assert delivery.deliver(consumer, _message(2, value=b'{"n": 2}')) is Outcome.HANDLED
    assert attempts == [1, 1, 1, 2]

    assert _told(instrumentation) == {HANDLED: (1, 1), RETRIED: (2, 2), DROPPED: (1, 1)}


def test_a_stop_during_the_retry_pause_is_a_delivery_that_will_be_made_again() -> None:
    """The handling failed, and the message is delivered again — after a restart, here."""
    instrumentation = Instrumentation()
    delivery = _delivery(
        _failing(RuntimeError("the database is away")),
        [],
        instrumentation=instrumentation,
        stop_during_pause=True,
    )

    assert delivery.deliver(FakeConsumer(), _message(1)) is Outcome.STOP

    assert _told(instrumentation) == {HANDLED: (None, None), RETRIED: (1, 1), DROPPED: (None, None)}


def test_a_record_that_is_not_json_is_one_delivery_dropped() -> None:
    instrumentation = Instrumentation()
    delivery = _delivery(lambda message: None, [], instrumentation=instrumentation)

    outcome = delivery.deliver(FakeConsumer(), _message(3, value=b"not json"))

    assert outcome is Outcome.DEAD_LETTERED
    assert _told(instrumentation) == {HANDLED: (None, None), RETRIED: (None, None), DROPPED: (1, 1)}


def test_the_time_of_a_delivery_is_the_handling_s_and_not_what_follows_it(monkeypatch) -> None:
    """Told where the handler returned or raised: neither the keeping of a dead letter nor the
    wait before the next delivery is in the time."""
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(delivery_module, "time", SimpleNamespace(perf_counter=lambda: clock.now))
    instrumentation = Instrumentation()

    class SlowToKeep(DeadLetters):
        def record(self, dead_letter) -> bool:
            clock.now = 400.0  # keeping it took a while
            return super().record(dead_letter)

    def handler(message) -> None:
        clock.now += 0.25  # the handling took a quarter of a second
        raise RuntimeError("the database is away")

    def pause(seconds: float) -> bool:
        clock.now = 500.0  # and then the delivery waited
        return False

    delivery = EventDelivery(
        handler,
        handler_name=HANDLER,
        dead_letters=SlowToKeep(),
        max_attempts=2,
        pause=pause,
        instrumentation=instrumentation,
    )
    consumer = FakeConsumer()
    clock.now = 10.0
    assert delivery.deliver(consumer, _message(1)) is Outcome.RETRY
    clock.now = 20.0
    assert delivery.deliver(consumer, _message(1)) is Outcome.DEAD_LETTERED

    def waited(outcome: str) -> float:
        return instrumentation.registry.get_sample_value(
            "kafka_consumer_processing_duration_seconds_sum",
            {"topic": "account.events.v1", "outcome": outcome},
        )

    assert (waited(RETRIED), waited(DROPPED)) == (0.25, 0.25)
