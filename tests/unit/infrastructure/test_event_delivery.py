"""EventDelivery — when an offset is committed, retried or skipped.

The policy behind the consumer thread, driven with a fake consumer; the
broker itself is covered by the real-broker integration test.
"""

import logging
from types import SimpleNamespace

import pytest

from app.application.ledger.exceptions import ConflictingAccountEventError
from app.infrastructure.events.delivery import EventDelivery, Outcome


class FakeConsumer:
    def __init__(self) -> None:
        self.commits = 0
        self.sought: list[int] = []

    def commit(self) -> None:
        self.commits += 1

    def seek(self, partition, offset: int) -> None:
        self.sought.append(offset)


def _message(offset: int, value: bytes = b'{"n": 1}') -> SimpleNamespace:
    return SimpleNamespace(topic="account.events.v1", partition=0, offset=offset, value=value)


def _delivery(handler, pauses: list, *, stop_during_pause: bool = False) -> EventDelivery:
    def pause(seconds: float) -> bool:
        pauses.append(seconds)
        return stop_during_pause

    return EventDelivery(handler, pause=pause)


def test_a_handled_message_is_committed() -> None:
    handled, consumer = [], FakeConsumer()
    delivery = _delivery(handled.append, [])

    outcome = delivery.deliver(consumer, _message(7, b'{"event_id": "abc", "schema_version": 1}'))

    assert outcome is Outcome.HANDLED
    assert handled == [{"event_id": "abc", "schema_version": 1}]
    assert (consumer.commits, consumer.sought) == (1, [])


def test_a_failed_delivery_is_seeked_back_and_nothing_is_committed() -> None:
    attempts, consumer, pauses = [], FakeConsumer(), []

    def handler(message) -> None:
        attempts.append(message)
        raise RuntimeError("database connection lost")

    outcome = _delivery(handler, pauses).deliver(consumer, _message(7))

    assert outcome is Outcome.RETRY
    assert len(attempts) == 1
    assert (consumer.commits, consumer.sought, pauses) == (0, [7], [1.0])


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


def test_a_message_that_keeps_failing_is_skipped_after_the_last_attempt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nothing may block the partition forever: after the last attempt the
    message is skipped, and the ERROR line is the operator's queue."""
    attempts, consumer, pauses = [], FakeConsumer(), []

    def handler(message) -> None:
        attempts.append(message)
        raise ConflictingAccountEventError("contradicts the ledger")

    delivery = _delivery(handler, pauses)
    first, second = delivery.deliver(consumer, _message(7)), delivery.deliver(consumer, _message(7))
    with caplog.at_level(logging.ERROR, logger="app.infrastructure.events.delivery"):
        last = delivery.deliver(consumer, _message(7))

    assert (first, second, last) == (Outcome.RETRY, Outcome.RETRY, Outcome.HANDLED)
    assert len(attempts) == 3
    assert (consumer.commits, consumer.sought, pauses) == (1, [7, 7], [1.0, 1.0])
    assert "poison message on account.events.v1[0]@7: skipped after 3 failed deliveries" in caplog.text
    assert "ConflictingAccountEventError: contradicts the ledger" in caplog.text


@pytest.mark.parametrize("value", [b"not json", b"", b"{", b'{"event_id": }'])
def test_a_message_that_is_not_an_event_fails_like_any_other(value: bytes) -> None:
    """It fails the same way every time, so the retries end by reporting it."""
    consumer = FakeConsumer()
    delivery = _delivery(lambda message: None, [])

    assert delivery.deliver(consumer, _message(3, value)) is Outcome.RETRY

    assert (consumer.commits, consumer.sought) == (0, [3])


def test_a_stop_during_the_retry_pause_is_reported() -> None:
    def handler(message) -> None:
        raise RuntimeError("boom")

    delivery = _delivery(handler, [], stop_during_pause=True)

    assert delivery.deliver(FakeConsumer(), _message(1)) is Outcome.STOP


def test_attempts_are_counted_per_message() -> None:
    """One message's failures must not make the next one poison."""
    handled, consumer = [], FakeConsumer()

    def handler(message) -> None:
        handled.append(message["n"])
        if message["n"] == "a":
            raise RuntimeError("a keeps failing")

    delivery = _delivery(handler, [])
    a = lambda: delivery.deliver(consumer, _message(1, b'{"n": "a"}'))  # noqa: E731
    assert (a(), a()) == (Outcome.RETRY, Outcome.RETRY)
    assert delivery.deliver(consumer, _message(2, b'{"n": "b"}')) is Outcome.HANDLED
    assert a() is Outcome.HANDLED  # a's third failed delivery: skipped

    assert handled == ["a", "a", "b", "a"]
    assert consumer.commits == 2


def test_a_handled_message_starts_with_a_clean_slate_if_it_ever_comes_back() -> None:
    """A crash after the effect but before the offset was committed
    redelivers a message: its earlier failures no longer count against it."""
    attempts, consumer = [], FakeConsumer()

    def handler(message) -> None:
        attempts.append(1)
        if len(attempts) >= 2:
            raise RuntimeError("fails once it is redelivered")

    delivery = _delivery(handler, [])
    assert delivery.deliver(consumer, _message(5)) is Outcome.HANDLED
    assert delivery.deliver(consumer, _message(5)) is Outcome.RETRY
    assert delivery.deliver(consumer, _message(5)) is Outcome.RETRY
    assert delivery.deliver(consumer, _message(5)) is Outcome.HANDLED

    assert len(attempts) == 4
