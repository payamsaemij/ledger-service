"""OutboxPublisher — announcing what the ledger recorded (in-memory ports).

The PostgreSQL-backed behaviour of the outbox table is covered by the
integration suite; these tests pin the pass's own logic: what goes out as
an envelope, what happens to an event the broker did not take, and that
the loop keeps running.
"""

import asyncio
from uuid import UUID, uuid4

import pytest

from app.application.ledger.events.outbox_publisher import OutboxPublisher
from app.application.ledger.events.ports import PendingOutboxEvent
from tests.support.events import at

TOPIC = "ledger.events.v1"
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
    def __init__(self, *rows: PendingOutboxEvent) -> None:
        self.rows = {row.event_id: row for row in rows}
        self.published: list[UUID] = []
        self.failures: list[UUID] = []

    def fetch_unpublished(self, limit: int) -> list[PendingOutboxEvent]:
        return [row for row in self.rows.values() if row.event_id not in self.published][:limit]

    def mark_published(self, event_id: UUID) -> None:
        self.published.append(event_id)

    def record_failure(self, event_id: UUID) -> None:
        self.failures.append(event_id)


class FakeBroker:
    """Takes everything, except the event types it refuses."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict]] = []
        self.refuses: set[str] = set()

    def publish(self, topic: str, key: str, envelope: dict) -> None:
        if envelope["event_type"] in self.refuses:
            raise ConnectionError("broker down")
        self.sent.append((topic, key, envelope))


def _row(event_type: str, payload: dict | None = None) -> PendingOutboxEvent:
    return PendingOutboxEvent(
        event_id=uuid4(),
        event_type=event_type,
        aggregate_id=uuid4(),
        payload=payload or {"account_number": "901019700101123456"},
        created_at=at(1),
        publish_attempts=0,
    )


def _publisher(*rows: PendingOutboxEvent, batch_limit: int = 100):
    outbox, broker = FakeOutbox(*rows), FakeBroker()
    publisher = OutboxPublisher(outbox=outbox, broker=broker, topic=TOPIC, batch_limit=batch_limit)
    return publisher, outbox, broker


def test_the_unpublished_events_go_out_as_envelopes_keyed_by_their_aggregate() -> None:
    rows = [_row("ledger.account.provisioned"), _row("ledger.account.provisioning_failed")]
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


def test_an_event_the_broker_did_not_take_stays_and_is_counted() -> None:
    kept, lost, later = _row("a"), _row("b"), _row("c")
    publisher, outbox, broker = _publisher(kept, lost, later)
    broker.refuses = {"b"}

    published = publisher.publish_pending()

    assert published == 2  # one failure never stops the batch
    assert [envelope["event_type"] for _, _, envelope in broker.sent] == ["a", "c"]
    assert (outbox.published, outbox.failures) == (
        [kept.event_id, later.event_id],
        [lost.event_id],
    )


def test_an_event_published_twice_is_still_one_event_to_its_consumers() -> None:
    """At-least-once: the broker may take an event and the acknowledgement get lost."""
    row = _row("ledger.account.provisioned")
    publisher, outbox, broker = _publisher(row)
    broker.refuses = {"ledger.account.provisioned"}
    publisher.publish_pending()
    broker.refuses = set()

    publisher.publish_pending()

    assert [envelope["event_id"] for _, _, envelope in broker.sent] == [str(row.event_id)]
    assert (outbox.published, outbox.failures) == ([row.event_id], [row.event_id])


def test_no_more_than_a_batch_is_published_per_cycle() -> None:
    rows = [_row(f"event-{number}") for number in range(5)]
    publisher, outbox, broker = _publisher(*rows, batch_limit=2)

    assert [publisher.publish_pending() for _ in range(4)] == [2, 2, 1, 0]

    assert [envelope["event_type"] for _, _, envelope in broker.sent] == [
        row.event_type for row in rows
    ]


def test_an_empty_outbox_is_a_quiet_cycle() -> None:
    publisher, outbox, broker = _publisher()

    assert publisher.publish_pending() == 0
    assert (broker.sent, outbox.published, outbox.failures) == ([], [], [])


def test_the_loop_publishes_one_batch_every_interval_and_survives_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = []

    class EndlessOutbox(FakeOutbox):
        """A new unpublished row on every fetch."""

        def fetch_unpublished(self, limit: int) -> list[PendingOutboxEvent]:
            return [_row("ledger.account.provisioned")]

    class FlakyBroker(FakeBroker):
        """Takes the second event, then the connection drops before it is acknowledged."""

        def publish(self, topic: str, key: str, envelope: dict) -> None:
            super().publish(topic, key, envelope)
            if len(self.sent) == 2:
                raise ConnectionError("broker went away")

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError()  # the application shuts down

    monkeypatch.setattr(asyncio, "sleep", sleep)
    outbox, broker = EndlessOutbox(), FlakyBroker()
    publisher = OutboxPublisher(outbox=outbox, broker=broker, topic=TOPIC)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(publisher.run_forever(5))

    assert sleeps == [5, 5, 5]  # one batch per interval, after each sleep
    assert len(broker.sent) == 2  # one batch per interval: the failed one never ended the loop
    assert (len(outbox.published), len(outbox.failures)) == (1, 1)
