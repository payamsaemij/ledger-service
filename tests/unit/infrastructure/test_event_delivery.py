"""EventDelivery — when an offset is committed, retried or given up on.

The policy behind the consumer thread, driven with a fake consumer and a
fake store: what is committed and when, how long a failing message waits
for its next delivery, and what is kept of a message the ledger gives up
on. PostgreSQL and the broker are covered by the integration suites.
"""

import json
import logging
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.application.ledger.events.ports import DeadLetter, Failure
from app.application.ledger.exceptions import ConflictingAccountEventError, UnprocessableEventError
from app.infrastructure.events.delivery import EventDelivery, Outcome
from tests.support.events import DeadLetters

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


def _message(offset: int, value: bytes = b'{"n": 1}', key: bytes | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        topic="account.events.v1", partition=0, offset=offset, key=key, value=value
    )


def _delivery(
    handler,
    pauses: list,
    *,
    stop_during_pause: bool = False,
    dead_letters=None,
    max_attempts: int = MAX_ATTEMPTS,
    backoff_seconds: float = 1.0,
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
