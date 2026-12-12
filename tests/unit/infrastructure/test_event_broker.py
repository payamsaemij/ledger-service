"""KafkaEventBroker — what the broker adapter does with a record, with a fake producer.

The broker itself is covered by the real-broker integration test; these
tests pin what the adapter decides on its own: what it sends, when it
reconnects, and — what the publisher relies on — which failures are the
event's own and which are the broker's. And what it tells the
instrumentation of each publish: sent or failed, and how long it took
(banking-observability, ``docs/standards/metrics.md``). And what it makes of
each where the application's tracing is given: a span under the span that was
open when the event was recorded, whose context the record carries
(banking-observability, ``docs/standards/traces.md``).
"""

import json
from types import SimpleNamespace

import pytest
from kafka.errors import KafkaTimeoutError, MessageSizeTooLargeError, NoBrokersAvailable
from prometheus_client import generate_latest

from app.application.ledger.exceptions import EventUnpublishableError
from app.infrastructure.events import broker as broker_module
from app.infrastructure.events.broker import KafkaEventBroker
from app.infrastructure.instrumentation import FAILED, SENT, Instrumentation
from app.infrastructure.tracing import ERROR_TYPE, trace_parent_of_the_span_open
from tests.support.events import A_TRACE_PARENT
from tests.support.metrics import sample, samples
from tests.support.tracing import ERROR, PRODUCER, UNSET, Kept, the_span

TOPIC = "ledger.events.v1"
ENVELOPE = {"event_id": "abc", "payload": {"account_number": "901019700101123456"}}
ENVELOPE_BYTES = json.dumps(ENVELOPE).encode("utf-8")


class Future:
    def __init__(self) -> None:
        self.error: Exception | None = None

    def get(self, timeout=None):
        if self.error is not None:
            raise self.error


class FakeProducer:
    """A ``KafkaProducer`` as ``KafkaEventBroker`` uses it, remembering what was done to it."""

    def __init__(self, **config) -> None:
        self.config = config
        self.sent: list[tuple[str, bytes, bytes]] = []
        self.headers: list[list[tuple[str, bytes]] | None] = []  # of each send, in order
        self.closed = False
        self.refuses_with: Exception | None = None
        self.loses_the_ack_of: list[bytes] = []

    def send(self, topic: str, key=None, value=None, headers=None) -> Future:
        if self.refuses_with is not None:
            raise self.refuses_with
        self.sent.append((topic, key, value))
        self.headers.append(headers)
        future = Future()
        if value in self.loses_the_ack_of:
            future.error = KafkaTimeoutError("no acknowledgement in time")
        return future

    def close(self, timeout=None) -> None:
        self.closed = True


@pytest.fixture
def producers(monkeypatch: pytest.MonkeyPatch) -> list[FakeProducer]:
    """Every producer the adapter creates, in order."""
    created: list[FakeProducer] = []

    def create(**config) -> FakeProducer:
        created.append(FakeProducer(**config))
        return created[-1]

    monkeypatch.setattr("app.infrastructure.events.broker.KafkaProducer", create)
    return created


def test_an_event_is_sent_as_json_under_its_key_and_asked_for_every_ack(producers) -> None:
    broker = KafkaEventBroker("127.0.0.1:9092")

    broker.publish(TOPIC, "a-key", ENVELOPE)

    (producer,) = producers
    assert producer.config["acks"] == "all"
    assert producer.sent == [(TOPIC, b"a-key", json.dumps(ENVELOPE).encode("utf-8"))]


def test_a_record_carries_the_trace_its_event_was_recorded_in_in_one_header(producers) -> None:
    broker = KafkaEventBroker("127.0.0.1:9092")

    broker.publish(TOPIC, "a-key", ENVELOPE, trace_parent=A_TRACE_PARENT)

    (producer,) = producers
    assert producer.headers == [[("traceparent", A_TRACE_PARENT.encode())]]
    # The value is the envelope as it was: the contract is not where a trace travels.
    assert producer.sent == [(TOPIC, b"a-key", json.dumps(ENVELOPE).encode("utf-8"))]


def test_a_record_whose_event_kept_no_trace_carries_no_header_at_all(producers) -> None:
    broker = KafkaEventBroker("127.0.0.1:9092")

    broker.publish(TOPIC, "a-key", ENVELOPE)

    (producer,) = producers
    assert producer.headers == [None]


def test_the_producer_is_created_lazily_and_then_kept(producers) -> None:
    broker = KafkaEventBroker("127.0.0.1:9092")
    assert producers == []  # a broker that is down at start-up breaks nothing

    broker.publish(TOPIC, "a-key", ENVELOPE)
    broker.publish(TOPIC, "a-key", ENVELOPE)

    assert len(producers) == 1
    assert len(producers[0].sent) == 2


def test_an_envelope_that_cannot_be_serialized_can_never_be_published(producers) -> None:
    broker = KafkaEventBroker("127.0.0.1:9092")

    with pytest.raises(EventUnpublishableError, match="cannot be serialized"):
        broker.publish(TOPIC, "a-key", {"payload": {"not": {"a", "set"}}})

    assert producers == []  # no broker was bothered with it


def test_a_record_the_broker_refuses_can_never_be_published(producers) -> None:
    broker = KafkaEventBroker("127.0.0.1:9092")
    broker.publish(TOPIC, "a-key", ENVELOPE)
    producers[0].refuses_with = MessageSizeTooLargeError("the message is 2 bytes too large")

    with pytest.raises(EventUnpublishableError, match="the broker refused the record"):
        broker.publish(TOPIC, "a-key", ENVELOPE)

    assert producers[0].closed  # its state is unknowable: the next publish reconnects


@pytest.mark.parametrize(
    "what_happens",
    [
        lambda producer: setattr(producer, "loses_the_ack_of", [json.dumps(ENVELOPE).encode()]),
        lambda producer: setattr(producer, "refuses_with", NoBrokersAvailable()),
    ],
    ids=["the acknowledgement is lost", "no broker can be reached"],
)
def test_a_broker_that_could_not_take_the_event_now_is_raised_as_it_is(producers, what_happens) -> None:
    """It says nothing against the event: the row goes on waiting, for as long as it takes."""
    broker = KafkaEventBroker("127.0.0.1:9092")
    broker.publish(TOPIC, "a-key", ENVELOPE)
    what_happens(producers[0])

    with pytest.raises((KafkaTimeoutError, NoBrokersAvailable)):
        broker.publish(TOPIC, "a-key", ENVELOPE)

    assert producers[0].closed
    broker.publish(TOPIC, "a-key", ENVELOPE)  # the broker is back
    assert len(producers) == 2  # a fresh connection, not the broken one


# --- what it tells the instrumentation ---


def _told(instrumentation: Instrumentation) -> dict[str, tuple[float | None, float | None]]:
    """What was told of sends to ``TOPIC``: for each outcome, how many, and how many were timed.

    A timed count is the sample of the histogram that carries the outcome's labels alone.
    """
    body = generate_latest(instrumentation.registry).decode()
    timed = {
        labels["outcome"]: value
        for name, labels, value in samples(body)
        if name == "kafka_producer_send_duration_seconds" and set(labels) == {"topic", "outcome"}
    }
    return {
        outcome: (
            sample(body, "kafka_producer_messages", topic=TOPIC, outcome=outcome),
            timed.get(outcome),
        )
        for outcome in (SENT, FAILED)
    }


def test_each_publish_is_told_by_what_the_broker_answered(producers) -> None:
    instrumentation = Instrumentation()
    broker = KafkaEventBroker("127.0.0.1:9092", instrumentation=instrumentation)
    broker.publish(TOPIC, "a-key", ENVELOPE)
    producers[0].loses_the_ack_of = [json.dumps(ENVELOPE).encode()]

    with pytest.raises(KafkaTimeoutError):
        broker.publish(TOPIC, "a-key", ENVELOPE)  # the broker did not acknowledge it

    assert _told(instrumentation) == {SENT: (1, 1), FAILED: (1, 1)}


def test_a_publish_at_whose_door_no_producer_could_be_made_is_a_send_that_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The broker is away and no producer can be made: the publisher waited for it all the same."""
    instrumentation = Instrumentation(producing=(TOPIC,))

    def none_can_be_made(**config) -> None:
        raise NoBrokersAvailable()

    monkeypatch.setattr(broker_module, "KafkaProducer", none_can_be_made)
    broker = KafkaEventBroker("127.0.0.1:9092", instrumentation=instrumentation)

    with pytest.raises(NoBrokersAvailable):
        broker.publish(TOPIC, "a-key", ENVELOPE)

    assert _told(instrumentation) == {SENT: (0, 0), FAILED: (1, 1)}


def test_an_event_that_cannot_be_serialized_is_no_send_at_all(producers) -> None:
    instrumentation = Instrumentation()
    broker = KafkaEventBroker("127.0.0.1:9092", instrumentation=instrumentation)

    with pytest.raises(EventUnpublishableError):
        broker.publish(TOPIC, "a-key", {"payload": {"not": {"a", "set"}}})

    assert _told(instrumentation) == {SENT: (None, None), FAILED: (None, None)}


def test_the_time_of_a_failed_send_is_the_broker_s_and_not_the_discarding_s(
    monkeypatch: pytest.MonkeyPatch, producers
) -> None:
    """Told as the send ends, before the producer is discarded — a discarding may wait for seconds."""
    # The clock: the send that is acknowledged, then the one that fails — and
    # what it would say once the producer had been discarded.
    clock = iter((100.0, 100.1, 200.0, 200.5, 205.0))
    monkeypatch.setattr(
        broker_module, "time", SimpleNamespace(perf_counter=lambda: next(clock, 999.0))
    )
    instrumentation = Instrumentation()
    broker = KafkaEventBroker("127.0.0.1:9092", instrumentation=instrumentation)
    broker.publish(TOPIC, "a-key", ENVELOPE)  # a producer is made and kept
    producers[0].loses_the_ack_of = [json.dumps(ENVELOPE).encode()]

    with pytest.raises(KafkaTimeoutError):
        broker.publish(TOPIC, "a-key", ENVELOPE)

    assert producers[0].closed
    assert _told(instrumentation)[FAILED] == (1, 1)
    waited = instrumentation.registry.get_sample_value(
        "kafka_producer_send_duration_seconds_sum", {"topic": TOPIC, "outcome": FAILED}
    )
    assert waited == 0.5


def test_nothing_is_told_where_no_instrumentation_was_given(producers) -> None:
    broker = KafkaEventBroker("127.0.0.1:9092")
    broker.publish(TOPIC, "a-key", ENVELOPE)
    assert broker._instrumentation is None


# --- what it makes of each publish ---


def _recorded_in(kept: Kept) -> str:
    """What an outbox row keeps: the context of the span open when its event was recorded."""
    with kept.tracing.tracer.start_as_current_span("a request"):
        kept_with_the_event = trace_parent_of_the_span_open()
    assert kept_with_the_event is not None
    return kept_with_the_event


def test_each_publish_is_a_span_under_the_span_that_was_open_when_its_event_was_recorded(
    producers,
) -> None:
    kept = Kept()
    broker = KafkaEventBroker("127.0.0.1:9092", tracing=kept.tracing)

    broker.publish(TOPIC, "a-key", ENVELOPE, trace_parent=_recorded_in(kept))

    request = the_span(kept.spans, "a request")
    published = the_span(kept.spans, f"publish {TOPIC}")
    assert published["kind"] == PRODUCER
    assert (published["trace_id"], published["parent_span_id"]) == (
        request["trace_id"],
        request["span_id"],
    )
    # The record carries the publishing's own context, and the envelope is as it was.
    ((name, value),) = producers[0].headers[0]
    assert (name, value.decode().split("-")[1:3]) == (
        "traceparent",
        [published["trace_id"], published["span_id"]],
    )
    assert producers[0].sent == [(TOPIC, b"a-key", ENVELOPE_BYTES)]


@pytest.mark.parametrize(
    ("what_happens", "raised", "said"),
    [
        (
            lambda producer: setattr(producer, "loses_the_ack_of", [ENVELOPE_BYTES]),
            KafkaTimeoutError,
            "KafkaTimeoutError",
        ),
        (
            lambda producer: setattr(producer, "refuses_with", NoBrokersAvailable()),
            NoBrokersAvailable,
            "NoBrokersAvailable",
        ),
        (
            lambda producer: setattr(
                producer, "refuses_with", MessageSizeTooLargeError("too large")
            ),
            EventUnpublishableError,
            "MessageSizeTooLargeError",
        ),
    ],
    ids=["the acknowledgement is lost", "no broker can be reached", "the record is refused"],
)
def test_a_publish_that_failed_is_a_span_in_error_by_what_the_broker_raised(
    producers, what_happens, raised, said
) -> None:
    """One span for each attempt: the two that failed say by what, and the one that was sent says nothing."""
    kept = Kept()
    broker = KafkaEventBroker("127.0.0.1:9092", tracing=kept.tracing)
    kept_with_the_event = _recorded_in(kept)
    # Each failed send costs the producer its connection: the next one is made anew.
    for _ in range(2):
        broker.publish(TOPIC, "a-key", ENVELOPE)  # makes a producer where none is
        what_happens(producers[-1])
        with pytest.raises(raised):
            broker.publish(TOPIC, "a-key", ENVELOPE, trace_parent=kept_with_the_event)
    broker.publish(TOPIC, "a-key", ENVELOPE, trace_parent=kept_with_the_event)  # the broker is back

    request = the_span(kept.spans, "a request")
    attempts = [held for held in kept.spans if held["name"] == f"publish {TOPIC}"]
    assert [(held["status"], held["attributes"].get(ERROR_TYPE)) for held in attempts] == [
        (ERROR, said),
        (ERROR, said),
        (UNSET, None),
    ]
    assert {held["parent_span_id"] for held in attempts} == {request["span_id"]}
    # The record of the attempt that was taken carries the publishing that took it.
    ((_, value),) = producers[-1].headers[0]
    assert value.decode().split("-")[2] == attempts[-1]["span_id"]


def test_a_record_whose_event_kept_no_trace_is_published_with_no_span_and_no_header(
    producers,
) -> None:
    kept = Kept()
    broker = KafkaEventBroker("127.0.0.1:9092", tracing=kept.tracing)

    broker.publish(TOPIC, "a-key", ENVELOPE)

    assert (producers[0].headers, kept.spans) == ([None], [])
