"""OutboxPublisher — announcing what the ledger recorded (in-memory ports).

The PostgreSQL-backed behaviour of the outbox table is covered by the
integration suite; these tests pin the pass's own logic: what goes out as
an envelope, what happens when the broker does not take an event, and that
the loop keeps running.
"""

import asyncio
import json
import logging
from uuid import UUID, uuid4

import pytest

from app.application.ledger.events.outbox_publisher import OutboxPublisher
from app.application.ledger.events.ports import PendingOutboxEvent
from app.application.ledger.exceptions import EventUnpublishableError
from tests.support.events import A_TRACE_PARENT, at

TOPIC = "ledger.events.v1"
PROVISIONED = "ledger.account.provisioned"
ENVELOPE_FIELDS = {
    "event_id",
    "event_type",
    "aggregate_id",
    "occurred_at",
    "producer",
    "schema_version",
    "payload",
}


class FakeOutbox:
    """The outbox as the publisher sees it: rows wait, get published, fail or are abandoned."""

    def __init__(self, *rows: PendingOutboxEvent) -> None:
        self.rows = {row.event_id: row for row in rows}
        self.published: list[UUID] = []
        self.failures: list[tuple[UUID, str]] = []  # (event, why) of every failed attempt
        self.abandoned: dict[UUID, str] = {}  # event -> why it was set aside
        self.requeued: list[UUID] = []

    def fetch_unpublished(self, limit: int) -> list[PendingOutboxEvent]:
        waiting = [
            row
            for row in self.rows.values()
            if row.event_id not in self.published and row.event_id not in self.abandoned
        ]
        return waiting[:limit]

    def mark_published(self, event_id: UUID) -> None:
        self.published.append(event_id)

    def record_failure(self, event_id: UUID, error: str) -> None:
        self.failures.append((event_id, error))

    def abandon(self, event_id: UUID, error: str) -> None:
        self.abandoned[event_id] = error

    def requeue_abandoned(self) -> int:
        requeued = list(self.abandoned)
        self.requeued.extend(requeued)
        self.abandoned.clear()
        return len(requeued)


class FakeBroker:
    """Takes everything — except while it is away, and what it will never take."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict]] = []
        self.contexts: list[str | None] = []  # the trace each record was sent with
        self.away_for: set[int] = set()  # by payload number: it cannot take it now
        self.refuses: set[int] = set()  # by payload number: it will never take it
        self.loses_the_ack_of: set[int] = set()  # it takes it, then the answer is lost

    def publish(
        self, topic: str, key: str, envelope: dict, *, trace_parent: str | None = None
    ) -> None:
        number = envelope["payload"]["n"]
        if number in self.away_for:
            raise ConnectionError("broker down")
        if number in self.refuses:
            raise EventUnpublishableError("the broker refused the record")
        self.sent.append((topic, key, envelope))
        self.contexts.append(trace_parent)
        if number in self.loses_the_ack_of:
            raise ConnectionError("broker went away")


def _row(number: int, *, trace_parent: str | None = None) -> PendingOutboxEvent:
    return PendingOutboxEvent(
        event_id=uuid4(),
        event_type=PROVISIONED,
        aggregate_id=uuid4(),
        payload={"n": number},
        created_at=at(1),
        publish_attempts=0,
        trace_parent=trace_parent,
    )


def _publisher(*rows: PendingOutboxEvent, batch_limit: int = 100):
    outbox, broker = FakeOutbox(*rows), FakeBroker()
    publisher = OutboxPublisher(outbox=outbox, broker=broker, topic=TOPIC, batch_limit=batch_limit)
    return publisher, outbox, broker


def _sent_numbers(broker: FakeBroker) -> list[int]:
    return [envelope["payload"]["n"] for _, _, envelope in broker.sent]


def test_the_waiting_events_go_out_as_envelopes_keyed_by_their_aggregate() -> None:
    rows = [_row(1), _row(2)]
    publisher, outbox, broker = _publisher(*rows)

    published = publisher.publish_pending()

    assert published == 2
    assert [(topic, key) for topic, key, _ in broker.sent] == [
        (TOPIC, str(row.aggregate_id)) for row in rows
    ]
    for (_, _, envelope), row in zip(broker.sent, rows, strict=True):
        assert set(envelope) == ENVELOPE_FIELDS
        assert envelope["event_id"] == str(row.event_id)  # minted when the row was written
        assert envelope["aggregate_id"] == str(row.aggregate_id)
        assert (envelope["event_type"], envelope["payload"]) == (row.event_type, row.payload)
        assert envelope["occurred_at"] == "2026-01-01T12:00:01Z"
        assert (envelope["producer"], envelope["schema_version"]) == ("ledger-service", 1)
    assert outbox.published == [row.event_id for row in rows]  # only once the broker took them


def test_each_event_leaves_with_the_trace_it_was_recorded_in_and_nowhere_else() -> None:
    """In the record's header, never in the envelope: the contract is what it was."""
    # The second was recorded outside every span.
    rows = [_row(1, trace_parent=A_TRACE_PARENT), _row(2)]
    publisher, _, broker = _publisher(*rows)

    publisher.publish_pending()

    assert broker.contexts == [A_TRACE_PARENT, None]
    for _, _, envelope in broker.sent:
        assert set(envelope) == ENVELOPE_FIELDS
        assert A_TRACE_PARENT not in json.dumps(envelope)


def test_an_event_the_broker_did_not_take_ends_the_cycle_and_waits_with_what_is_behind_it() -> None:
    """Nothing published later may overtake it: the events of one account land in order."""
    rows = [_row(number) for number in (1, 2, 3)]
    publisher, outbox, broker = _publisher(*rows)
    broker.away_for = {2}

    published = publisher.publish_pending()

    assert published == 1
    assert _sent_numbers(broker) == [1]
    assert outbox.failures == [(rows[1].event_id, "ConnectionError: broker down")]
    assert (outbox.abandoned, outbox.published) == ({}, [rows[0].event_id])

    broker.away_for = set()  # the broker is back

    assert publisher.publish_pending() == 2
    assert _sent_numbers(broker) == [1, 2, 3]


def test_a_broker_that_is_away_costs_one_attempt_a_cycle_not_one_per_row() -> None:
    """Otherwise a hundred waiting rows would each wait out the broker's timeout."""
    rows = [_row(number) for number in (1, 2, 3)]
    publisher, outbox, broker = _publisher(*rows)
    broker.away_for = {1, 2, 3}

    publisher.publish_pending()
    publisher.publish_pending()

    assert broker.sent == []
    assert outbox.failures == [(rows[0].event_id, "ConnectionError: broker down")] * 2  # once per cycle
    assert outbox.abandoned == {}  # a broker that is away says nothing against the event


def test_an_event_the_broker_will_never_take_is_abandoned_and_the_rest_go_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = [_row(number) for number in (1, 2, 3)]
    publisher, outbox, broker = _publisher(*rows)
    broker.refuses = {2}

    with caplog.at_level(logging.ERROR, logger="app.application.ledger.events.outbox_publisher"):
        published = publisher.publish_pending()

    assert published == 2
    assert _sent_numbers(broker) == [1, 3]
    assert outbox.abandoned == {rows[1].event_id: "EventUnpublishableError: the broker refused the record"}
    assert (outbox.failures, outbox.published) == ([], [rows[0].event_id, rows[2].event_id])
    (line,) = caplog.records
    assert line.getMessage() == (
        "an outbox event cannot be published and is abandoned; it waits until it is re-queued"
    )
    assert (line.event_id, line.event_type) == (str(rows[1].event_id), rows[1].event_type)
    assert line.exc_info[1].args[0] == "the broker refused the record"


def test_an_abandoned_event_stays_aside_until_it_is_requeued() -> None:
    row = _row(1)
    publisher, outbox, broker = _publisher(row)
    broker.refuses = {1}
    publisher.publish_pending()

    assert publisher.publish_pending() == 0  # not fetched again: it would fail the same way
    assert broker.sent == []

    broker.refuses = set()  # whatever kept the broker from taking it is fixed
    assert publisher.requeue_abandoned() == 1
    assert publisher.publish_pending() == 1
    assert _sent_numbers(broker) == [1]
    assert (outbox.abandoned, outbox.requeued, outbox.published) == ({}, [row.event_id], [row.event_id])


def test_an_event_published_twice_is_still_one_event_to_its_consumers() -> None:
    """At-least-once: the broker may take an event and the acknowledgement get lost."""
    row = _row(1)
    publisher, outbox, broker = _publisher(row)
    broker.loses_the_ack_of = {1}

    publisher.publish_pending()
    broker.loses_the_ack_of = set()
    publisher.publish_pending()  # the row is still waiting: the broker never acknowledged it

    assert [envelope["event_id"] for _, _, envelope in broker.sent] == [str(row.event_id)] * 2
    assert (outbox.failures, outbox.published) == (
        [(row.event_id, "ConnectionError: broker went away")],
        [row.event_id],
    )


def test_no_more_than_a_batch_is_published_per_cycle() -> None:
    rows = [_row(number) for number in range(5)]
    publisher, outbox, broker = _publisher(*rows, batch_limit=2)

    assert [publisher.publish_pending() for _ in range(4)] == [2, 2, 1, 0]

    assert _sent_numbers(broker) == [row.payload["n"] for row in rows]


def test_an_empty_outbox_is_a_quiet_cycle() -> None:
    publisher, outbox, broker = _publisher()

    assert publisher.publish_pending() == 0
    assert (broker.sent, outbox.published, outbox.failures, outbox.abandoned) == ([], [], [], {})


def test_the_loop_publishes_one_batch_every_interval_and_survives_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = []

    class EndlessOutbox(FakeOutbox):
        """A new waiting row on every fetch."""

        def fetch_unpublished(self, limit: int) -> list[PendingOutboxEvent]:
            return [_row(len(self.published) + len(self.failures) + 1)]

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError()  # the application shuts down

    monkeypatch.setattr(asyncio, "sleep", sleep)
    broker = FakeBroker()
    broker.loses_the_ack_of = {2}  # the second event is taken, but never acknowledged
    outbox = EndlessOutbox()
    publisher = OutboxPublisher(outbox=outbox, broker=broker, topic=TOPIC)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(publisher.run_forever(5))

    assert sleeps == [5, 5, 5]  # one batch per interval, after each sleep
    assert len(broker.sent) == 2  # one batch per interval: the failed one never ended the loop
    assert (len(outbox.published), len(outbox.failures)) == (1, 1)
