"""EventConsumerThread — the loop around the delivery, with a fake consumer in place of Kafka.

These tests pin what the thread does around the delivery policy: it
handles what the topic gives in order, retries a failed message before the
rest of its batch, stops when asked, and reconnects — with backoff — when
the broker is down. And that each message goes to its handler with the
context its record carries. The broker itself is covered by the real-broker
test.
"""

import logging
from types import SimpleNamespace

from kafka.structs import TopicPartition
from prometheus_client import generate_latest

from app.application.ledger.events.ports import Failure
from app.application.ledger.exceptions import UnprocessableEventError
from app.infrastructure.events.consumer import EventConsumerThread
from app.infrastructure.instrumentation import DROPPED, HANDLED, RETRIED, Instrumentation
from app.infrastructure.logging import span_open
from tests.support.events import A_CALLERS_SPAN, A_TRACE, A_TRACE_PARENT, DeadLetters
from tests.support.metrics import sample
from tests.support.tracing import CONSUMER, Kept

PARTITION = TopicPartition("account.events.v1", 0)
LOGGER = "app.infrastructure.events.consumer"


def _message(offset: int) -> SimpleNamespace:
    """A message whose payload says its own offset."""
    return SimpleNamespace(
        topic="account.events.v1",
        partition=0,
        offset=offset,
        key=None,
        value=b'{"n": %d}' % offset,
        headers=[],
    )


class FakeConsumer:
    """Hands out the given batches, one per poll; after that, nothing."""

    def __init__(self, batches: list[list], *, fails_polls: int = 0) -> None:
        self._batches = iter(batches)
        self._fails_polls = fails_polls
        self.commits = 0
        self.sought: list[int] = []
        self.closed = False

    def poll(self, timeout_ms: int = 0, max_records: int | None = None) -> dict:
        if self._fails_polls:
            self._fails_polls -= 1
            raise ConnectionError("broker went away")
        try:
            batch = next(self._batches)
        except StopIteration:
            return {}
        return {PARTITION: batch}

    def commit(self) -> None:
        self.commits += 1

    def seek(self, partition, offset: int) -> None:
        self.sought.append(offset)

    def close(self, autocommit: bool = True) -> None:
        self.closed = True


def _thread(
    handler,
    consumers: list[FakeConsumer],
    *,
    connect=None,
    dead_letters=None,
    max_attempts: int = 6,
    measure_lag=None,
    lag_sample_seconds: float = 30.0,
    tracing=None,
    instrumentation=None,
) -> EventConsumerThread:
    """A consumer thread whose broker is the given consumers, one per connection."""
    connections = iter(consumers)
    return EventConsumerThread(
        bootstrap_servers="not used here",
        group_id="ledger-service-account-events-test",
        topic="account.events.v1",
        handler=handler,
        handler_name="ledger.account-lifecycle-test",
        dead_letters=dead_letters if dead_letters is not None else DeadLetters(),
        max_attempts=max_attempts,
        base_backoff_seconds=0,
        retry_backoff_seconds=0,
        lag_sample_seconds=lag_sample_seconds,
        measure_lag=measure_lag,
        connect=connect or (lambda: next(connections)),
        tracing=tracing,
        instrumentation=instrumentation,
    )


def _run(thread: EventConsumerThread) -> None:
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive(), "the consumer thread did not stop"


def test_it_handles_what_the_topic_gives_in_order_and_stops_when_asked() -> None:
    handled, thread = [], None

    def handler(message) -> None:
        handled.append(message["n"])
        if message["n"] == 3:
            thread.stop()

    consumer = FakeConsumer([[_message(1), _message(2)], [_message(3)]])
    thread = _thread(handler, [consumer])

    _run(thread)

    assert handled == [1, 2, 3]
    assert (consumer.commits, consumer.sought, consumer.closed) == (3, [], True)


def test_a_failed_message_is_retried_before_the_rest_of_its_batch() -> None:
    """The batch was fetched already when its first message failed. The rest
    is dropped and comes back behind the retry: nothing is handled ahead of
    the message the broker will give next."""
    handled, thread = [], None

    def handler(message) -> None:
        handled.append(message["n"])
        if message["n"] == 3:
            thread.stop()
        if message["n"] == 1 and handled.count(1) == 1:
            raise RuntimeError("database connection lost")

    batch = [_message(1), _message(2), _message(3)]
    consumer = FakeConsumer([batch, batch])
    # Only a failure of the consumer itself may reconnect: one connection is given.
    thread = _thread(handler, [consumer])

    _run(thread)

    assert handled == [1, 1, 2, 3]
    assert consumer.sought == [1]
    assert consumer.commits == 3  # the failed delivery committed nothing


def test_a_message_the_delivery_gives_up_on_does_not_stop_the_ones_behind_it() -> None:
    """Kept, its offset committed — and the partition moves on."""
    handled, thread, dead_letters = [], None, DeadLetters()

    def handler(message) -> None:
        handled.append(message["n"])
        if message["n"] == 3:
            thread.stop()
        if message["n"] == 2:
            raise UnprocessableEventError("it can never be applied")

    consumer = FakeConsumer([[_message(1), _message(2), _message(3)]])
    thread = _thread(handler, [consumer], dead_letters=dead_letters)

    _run(thread)

    assert handled == [1, 2, 3]
    assert (consumer.commits, consumer.sought) == (3, [])
    assert [(kept.offset, kept.failure) for kept in dead_letters.kept] == [
        (2, Failure.UNPROCESSABLE)
    ]


def test_a_message_that_keeps_failing_is_given_up_on_after_its_attempts_and_the_loop_goes_on() -> None:
    batch = [_message(1), _message(2), _message(3)]
    consumer = FakeConsumer([batch, batch, batch, batch])  # the broker gives it again after every seek
    handled, thread, dead_letters = [], None, DeadLetters()

    def handler(message) -> None:
        handled.append(message["n"])
        if message["n"] == 3:
            thread.stop()
        if message["n"] == 1:
            raise RuntimeError("database connection lost")

    thread = _thread(handler, [consumer], dead_letters=dead_letters, max_attempts=3)

    _run(thread)

    assert handled == [1, 1, 1, 2, 3]  # three deliveries of the first message, then the rest
    assert (consumer.sought, consumer.commits) == ([1, 1], 3)  # its dead letter, then 2 and 3
    assert [(kept.offset, kept.failure, kept.attempts) for kept in dead_letters.kept] == [
        (1, Failure.RETRIES_EXHAUSTED, 3)
    ]


def test_the_lag_is_measured_after_each_poll_and_then_only_after_its_interval() -> None:
    """How far behind the topic the consumer is: known only to the thread itself."""
    measurements = iter((5, 2))
    handled, thread = [], None

    def handler(message) -> None:
        handled.append(message["n"])
        if message["n"] == 2:
            thread.stop()

    consumer = FakeConsumer([[_message(1)], [_message(2)]])
    thread = _thread(
        handler,
        [consumer],
        measure_lag=lambda consumer: next(measurements),
        lag_sample_seconds=0,
    )

    _run(thread)

    assert handled == [1, 2]
    assert (thread.lag.messages, thread.lag.sampled_at.utcoffset() is not None) == (2, True)


def test_the_lag_is_measured_once_when_the_consumer_joins_and_then_after_its_interval() -> None:
    measurements, handled, thread = [], [], None

    def handler(message) -> None:
        handled.append(message["n"])
        if message["n"] == 2:
            thread.stop()

    consumer = FakeConsumer([[_message(1)], [_message(2)]])
    thread = _thread(handler, [consumer], measure_lag=lambda consumer: measurements.append(1) or 7)

    _run(thread)  # the default interval is half a minute

    assert (len(measurements), thread.lag.messages) == (1, 7)


def test_with_nothing_to_measure_with_the_lag_is_never_known() -> None:
    handled, thread = [], None

    def handler(message) -> None:
        handled.append(message["n"])
        thread.stop()

    thread = _thread(handler, [FakeConsumer([[_message(1)]])])

    _run(thread)

    assert handled == [1]
    assert thread.lag is None


def test_a_measurement_that_fails_costs_no_message_and_keeps_the_one_before() -> None:
    readings = iter((4, ConnectionError("broker went away")))

    def measure(consumer) -> int:
        reading = next(readings)
        if isinstance(reading, Exception):
            raise reading
        return reading

    handled, thread = [], None

    def handler(message) -> None:
        handled.append(message["n"])
        if message["n"] == 2:
            thread.stop()

    consumer = FakeConsumer([[_message(1)], [_message(2)]])
    thread = _thread(handler, [consumer], measure_lag=measure, lag_sample_seconds=0)

    _run(thread)

    assert handled == [1, 2]
    assert thread.lag.messages == 4


def test_no_partition_to_measure_leaves_the_last_measurement_standing() -> None:
    """A group that is rebalancing holds no partition; its lag is not zero, it is unknown."""
    readings = iter((9, None))
    handled, thread = [], None

    def handler(message) -> None:
        handled.append(message["n"])
        if message["n"] == 2:
            thread.stop()

    consumer = FakeConsumer([[_message(1)], [_message(2)]])
    thread = _thread(
        handler, [consumer], measure_lag=lambda consumer: next(readings), lag_sample_seconds=0
    )

    _run(thread)

    assert handled == [1, 2]
    assert thread.lag.messages == 9


def test_nothing_after_a_stop_is_handled_even_if_it_was_already_fetched() -> None:
    handled, thread = [], None

    def handler(message) -> None:
        handled.append(message["n"])
        if message["n"] == 2:
            thread.stop()

    consumer = FakeConsumer([[_message(1), _message(2), _message(3)]])
    thread = _thread(handler, [consumer])

    _run(thread)

    assert handled == [1, 2]
    assert (consumer.commits, consumer.closed) == (2, True)


def test_a_broker_that_is_down_at_start_is_retried_with_backoff(caplog) -> None:
    handled, thread, connections = [], None, []

    def connect() -> FakeConsumer:
        connections.append(1)
        if len(connections) < 3:
            raise ConnectionError("broker down")
        return consumer

    def handler(message) -> None:
        handled.append(message["n"])
        thread.stop()

    consumer = FakeConsumer([[_message(1)]])
    thread = _thread(handler, [], connect=connect)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _run(thread)

    assert (len(connections), handled) == (3, [1])
    retried = [record for record in caplog.records if record.name == LOGGER]
    assert [record.getMessage() for record in retried] == [
        "the kafka consumer could not be made; it is tried again"
    ] * 2
    assert [record.exc_info[0] for record in retried] == [ConnectionError] * 2


def test_a_broker_failure_in_the_loop_reconnects_and_carries_on(caplog) -> None:
    handled, thread = [], None

    def handler(message) -> None:
        handled.append(message["n"])
        thread.stop()

    first = FakeConsumer([], fails_polls=1)
    second = FakeConsumer([[_message(1)]])
    thread = _thread(handler, [first, second])

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _run(thread)

    assert handled == [1]
    assert (first.closed, second.closed) == (True, True)
    (failed,) = [record for record in caplog.records if record.name == LOGGER]
    assert failed.getMessage() == "the kafka consumer failed; it is made again"


def test_a_thread_stopped_before_it_starts_never_touches_the_broker() -> None:
    connections = []
    thread = _thread(
        lambda message: None, [], connect=lambda: connections.append(1) or FakeConsumer([])
    )

    thread.stop()
    thread.run()  # synchronously: nothing should happen at all

    assert connections == []


def test_each_message_goes_to_its_handler_in_the_trace_its_record_came_in() -> None:
    """Two records of one batch, each carrying the trace its event was recorded in."""
    kept, inside, thread = Kept(), [], None
    another_trace = "00-" + "1" * 32 + "-" + "2" * 16 + "-01"

    def handler(message) -> None:
        inside.append(span_open())
        if message["n"] == 2:
            thread.stop()

    def a_record(offset: int, trace_parent: str) -> SimpleNamespace:
        record = _message(offset)
        record.headers = [("traceparent", trace_parent.encode())]
        return record

    consumer = FakeConsumer([[a_record(1, A_TRACE_PARENT), a_record(2, another_trace)]])
    thread = _thread(handler, [consumer], tracing=kept.tracing)

    _run(thread)

    first, second = kept.spans  # in the order they ended: each before the next message is handled
    assert inside == [
        (first["trace_id"], first["span_id"]),
        (second["trace_id"], second["span_id"]),
    ]
    assert [(span["name"], span["kind"]) for span in (first, second)] == [
        ("process account.events.v1", CONSUMER)
    ] * 2
    assert (first["trace_id"], first["parent_span_id"]) == (A_TRACE, A_CALLERS_SPAN)
    assert (second["trace_id"], second["parent_span_id"]) == ("1" * 32, "2" * 16)
    assert consumer.commits == 2


def test_each_delivery_the_thread_makes_is_told_to_the_instrumentation() -> None:
    """The thread hands the delivery the instrumentation it was given."""
    instrumentation, thread = Instrumentation(consuming=("account.events.v1",)), None

    def handler(message) -> None:
        if message["n"] == 2:
            thread.stop()

    thread = _thread(
        handler, [FakeConsumer([[_message(1), _message(2)]])], instrumentation=instrumentation
    )

    _run(thread)

    body = generate_latest(instrumentation.registry).decode()
    assert [
        sample(body, "kafka_consumer_deliveries", topic="account.events.v1", outcome=outcome)
        for outcome in (HANDLED, RETRIED, DROPPED)
    ] == [2, 0, 0]
