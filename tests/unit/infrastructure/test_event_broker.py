"""KafkaEventBroker — what the broker adapter does with a record, with a fake producer.

The broker itself is covered by the real-broker integration test; these
tests pin what the adapter decides on its own: what it sends, when it
reconnects, and — what the publisher relies on — which failures are the
event's own and which are the broker's.
"""

import json

import pytest
from kafka.errors import KafkaTimeoutError, MessageSizeTooLargeError, NoBrokersAvailable

from app.application.ledger.exceptions import EventUnpublishableError
from app.infrastructure.events.broker import KafkaEventBroker
from tests.support.events import A_TRACE_PARENT

TOPIC = "ledger.events.v1"
ENVELOPE = {"event_id": "abc", "payload": {"account_number": "901019700101123456"}}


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
