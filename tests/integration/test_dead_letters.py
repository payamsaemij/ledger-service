"""Dead letters against real PostgreSQL — and the recovery they make possible.

The unit tests drive the delivery policy and the replay through fakes;
these show the table behind them does what the fakes promise: a message is
kept once, whole, with why; only a replay changes it; the database itself
refuses every other change. And the point of it all: a message the ledger
could not process is applied by a replay once it can — through the same
handler, in the same transaction as its inbox row, and never twice.
"""

import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.events.ports import DeadLetter, Failure
from app.application.ledger.events.replay_dead_letters import (
    ReplayDeadLettersHandler,
    ReplayReport,
)
from app.infrastructure.db.repositories.dead_letter_event import SqlAlchemyDeadLetterStore
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.infrastructure.events.delivery import EventDelivery, Outcome
from tests.support.database import count
from tests.support.events import (
    ALICES_NUMBER,
    CAROLS_NUMBER,
    account_opened,
    account_status_changed,
    at,
    given_up_on,
    on_the_wire,
)
from tests.support.schema import expect_constraint, expect_trigger, read_row, write
from tests.support.versions import ALedgerThatSpeaksVersion2, opening_v2

WHY = (
    "UnsupportedEventVersionError: account.opened with schema_version 2 is not a version"
    " the ledger speaks (it speaks 1)"
)
HANDLER = "ledger.account-lifecycle"
INSERT = (
    "INSERT INTO dead_letter_events"
    " (event_id, topic, partition, topic_offset, handler_name, value,"
    " failure, reason, attempts)"
    " VALUES (:id, 'account.events.v1', 0, :topic_offset, 'ledger.account-lifecycle', :value,"
    " 'UNPROCESSABLE', 'why', 3)"
)


def _row(**overrides) -> dict:
    return {"id": uuid4(), "topic_offset": 0, "value": '{"n": 1}', **overrides}


def _a_v2_opening() -> dict:
    return opening_v2(uuid4(), ALICES_NUMBER, occurred_at=at(0))


def _handlers(session_factory, *kinds) -> tuple[AccountLifecycleHandler, ...]:
    return tuple(kind(lambda: SqlAlchemyUnitOfWork(session_factory)) for kind in kinds)


def _kept_row(engine, event_id) -> tuple:
    """(value, failure, reason, attempts, replay attempts, replayed, last error) of one dead letter."""
    return read_row(
        engine,
        "SELECT value, failure, reason, attempts, replay_attempts, replayed_at IS NOT NULL,"
        " last_error FROM dead_letter_events WHERE event_id = :id",
        {"id": event_id},
    )


def _status(engine, number: str) -> str:
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT status FROM ledger_accounts WHERE reference = :reference"),
            {"reference": number},
        ).scalar_one()


class FakeConsumer:
    def __init__(self) -> None:
        self.commits = 0
        self.sought: list[int] = []

    def commit(self) -> None:
        self.commits += 1

    def seek(self, partition, offset: int) -> None:
        self.sought.append(offset)


def _kafka_message(offset: int, value: bytes) -> SimpleNamespace:
    return SimpleNamespace(
        topic="account.events.v1",
        partition=0,
        offset=offset,
        key=None,
        value=value,
        headers=[],
    )


def _delivery(handler, store, *, max_attempts: int = 6) -> EventDelivery:
    return EventDelivery(
        handler,
        handler_name=HANDLER,
        dead_letters=store,
        max_attempts=max_attempts,
        backoff_seconds=0,
        pause=lambda seconds: False,
    )


def _the_same_message(kept: DeadLetter) -> DeadLetter:
    return kept


def _the_same_event_id_from_another_place(kept: DeadLetter) -> DeadLetter:
    return replace(kept, offset=8)


def _the_same_place_without_an_event_id(kept: DeadLetter) -> DeadLetter:
    return given_up_on(
        "not json", failure=Failure.UNPROCESSABLE, reason="not JSON", offset=kept.offset
    )


class TestTheStore:
    def test_a_message_is_kept_whole(self, session_factory, engine):
        store = SqlAlchemyDeadLetterStore(session_factory)
        message = _a_v2_opening()
        kept = given_up_on(message, failure=Failure.UNPROCESSABLE, reason=WHY, offset=7)

        assert store.record(kept) is True

        assert read_row(
            engine,
            "SELECT event_id, topic, partition, topic_offset, key, value, handler_name, event_type,"
            " schema_version, failure, reason, attempts, failed_at IS NOT NULL, replay_attempts,"
            " replayed_at FROM dead_letter_events",
            {},
        ) == (
            kept.event_id,
            "account.events.v1",
            0,
            7,
            None,
            json.dumps(message),
            HANDLER,
            "account.opened",
            2,
            "UNPROCESSABLE",
            WHY,
            1,
            True,
            0,
            None,
        )

    @pytest.mark.parametrize(
        "again",
        [_the_same_message, _the_same_event_id_from_another_place, _the_same_place_without_an_event_id],
        ids=["the same message", "the same event id elsewhere", "the same place without an id"],
    )
    def test_a_message_is_kept_once(self, session_factory, engine, again):
        store = SqlAlchemyDeadLetterStore(session_factory)
        kept = given_up_on(_a_v2_opening(), failure=Failure.UNPROCESSABLE, reason=WHY, offset=7)
        assert store.record(kept) is True

        assert store.record(again(kept)) is False

        assert count(engine, "dead_letter_events") == 1

    def test_two_different_messages_are_both_kept(self, session_factory, engine):
        store = SqlAlchemyDeadLetterStore(session_factory)

        recorded = [
            store.record(
                given_up_on(message, failure=Failure.UNPROCESSABLE, reason=WHY, offset=number)
            )
            for number, message in enumerate([_a_v2_opening(), _a_v2_opening()])
        ]

        assert recorded == [True, True]
        assert count(engine, "dead_letter_events") == 2

    def test_what_is_kept_is_what_the_replay_finds_oldest_first(self, session_factory):
        store = SqlAlchemyDeadLetterStore(session_factory)
        messages = [_a_v2_opening(), _a_v2_opening()]
        kept = [
            given_up_on(message, failure=Failure.RETRIES_EXHAUSTED, reason="down", attempts=6, offset=n)
            for n, message in enumerate(messages)
        ]
        for one in kept:
            store.record(one)

        found = store.pending(10)

        assert [(one.event_id, one.value, one.failure, one.attempts) for one in found] == [
            (one.event_id, json.dumps(message), Failure.RETRIES_EXHAUSTED, 6)
            for one, message in zip(kept, messages, strict=True)
        ]
        assert [one.dead_letter_id for one in store.pending(1)] == [
            found[0].dead_letter_id
        ]  # at most the limit, from the oldest

    def test_a_replay_that_takes_the_message_stamps_it_once_and_it_stops_waiting(
        self, session_factory, engine
    ):
        store = SqlAlchemyDeadLetterStore(session_factory)
        kept = given_up_on(_a_v2_opening(), failure=Failure.UNPROCESSABLE, reason=WHY)
        store.record(kept)
        (found,) = store.pending(10)

        store.mark_replay_failed(found.dead_letter_id, "still cannot")
        store.mark_replayed(found.dead_letter_id)
        store.mark_replayed(found.dead_letter_id)  # one that finds it resolved already

        assert _kept_row(engine, kept.event_id) == (kept.value, "UNPROCESSABLE", WHY, 1, 2, True, None)
        assert store.pending(10) == ()

    def test_a_replay_that_fails_leaves_the_message_waiting_with_why(self, session_factory, engine):
        store = SqlAlchemyDeadLetterStore(session_factory)
        kept = given_up_on(_a_v2_opening(), failure=Failure.UNPROCESSABLE, reason=WHY)
        store.record(kept)
        (found,) = store.pending(10)

        store.mark_replay_failed(found.dead_letter_id, WHY)

        assert _kept_row(engine, kept.event_id) == (kept.value, "UNPROCESSABLE", WHY, 1, 1, False, WHY)
        (waiting,) = store.pending(10)
        assert (waiting.dead_letter_id, waiting.replay_attempts, waiting.last_error) == (
            found.dead_letter_id,
            1,
            WHY,
        )


class TestWhatTheDatabaseInsistsOn:
    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE dead_letter_events SET value = '{}'",
            "UPDATE dead_letter_events SET reason = 'rewritten'",
            "UPDATE dead_letter_events SET attempts = 9",
            "UPDATE dead_letter_events SET event_id = NULL",
            "UPDATE dead_letter_events SET failed_at = now()",
            "UPDATE dead_letter_events SET failure = 'RETRIES_EXHAUSTED'",
            "UPDATE dead_letter_events SET topic_offset = 1",
            "UPDATE dead_letter_events SET schema_version = 1",
        ],
    )
    def test_what_arrived_and_why_it_failed_cannot_be_rewritten(self, engine, statement):
        write(engine, INSERT, _row())

        expect_trigger(engine, statement, {}, "says what it says")

        assert count(engine, "dead_letter_events") == 1

    def test_a_dead_letter_is_never_deleted(self, engine):
        write(engine, INSERT, _row())

        expect_trigger(engine, "DELETE FROM dead_letter_events", {}, "never deleted")

        assert count(engine, "dead_letter_events") == 1

    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE dead_letter_events SET last_error = 'x'",
            "UPDATE dead_letter_events SET replay_attempts = replay_attempts + 1",
            "UPDATE dead_letter_events SET replay_attempts = replay_attempts + 2, last_replay_at = now()",
        ],
        ids=["a note without a replay", "a count without a stamp", "two attempts in one go"],
    )
    def test_a_dead_letter_changes_only_by_a_replay(self, engine, statement):
        write(engine, INSERT, _row())

        expect_trigger(engine, statement, {}, "changes only by a replay")

    def test_an_already_replayed_dead_letter_cannot_change_again(self, engine):
        write(engine, INSERT, _row())
        write(
            engine,
            "UPDATE dead_letter_events SET replay_attempts = replay_attempts + 1,"
            " last_replay_at = now(), replayed_at = now()",
            {},
        )

        expect_trigger(engine, "UPDATE dead_letter_events SET last_error = 'x'", {}, "already replayed")

    def test_a_replay_is_stamped_later_than_the_one_before(self, engine):
        write(engine, INSERT, _row())
        write(
            engine,
            "UPDATE dead_letter_events SET replay_attempts = replay_attempts + 1,"
            " last_replay_at = now() - interval '1 day'",
            {},
        )

        expect_trigger(
            engine,
            "UPDATE dead_letter_events SET replay_attempts = replay_attempts + 1,"
            " last_replay_at = now() - interval '2 days'",
            {},
            "changes only by a replay",
        )

    def test_the_reason_must_be_one_the_ledger_knows(self, engine):
        expect_constraint(
            engine,
            INSERT.replace("'UNPROCESSABLE'", "'GAVE_UP'"),
            _row(),
            "CheckViolation",
            "ck_dead_letter_events_failure_values",
        )

    def test_a_message_was_delivered_at_least_once(self, engine):
        expect_constraint(
            engine,
            INSERT.replace("'why', 3", "'why', 0"),
            _row(),
            "CheckViolation",
            "ck_dead_letter_events_attempts_positive",
        )

    @pytest.mark.parametrize(
        ("columns", "values", "constraint"),
        [
            ("last_replay_at", "now()", "ck_dead_letter_events_stamped_only_with_a_replay"),
            ("replay_attempts", "1", "ck_dead_letter_events_replayed_only_after_a_replay"),
            (
                "replay_attempts, replayed_at",
                "0, now()",
                "ck_dead_letter_events_resolved_by_a_replay",
            ),
        ],
        ids=["a stamp without a count", "a count without a stamp", "resolved without a replay"],
    )
    def test_a_replay_is_counted_whenever_it_is_stamped(self, engine, columns, values, constraint):
        statement = (
            "INSERT INTO dead_letter_events"
            " (event_id, topic, partition, topic_offset, handler_name,"
            f" value, failure, reason, attempts, {columns})"
            " VALUES (:id, 'account.events.v1', 0, 0, 'ledger.account-lifecycle', '{}',"
            f" 'UNPROCESSABLE', 'why', 1, {values})"
        )

        expect_constraint(engine, statement, {"id": uuid4()}, "CheckViolation", constraint)


class TestWhatTheDeliveryKeeps:
    def test_an_event_the_ledger_cannot_process_is_kept_and_the_partition_moves_on(
        self, session_factory, engine
    ):
        (handler,) = _handlers(session_factory, AccountLifecycleHandler)
        store = SqlAlchemyDeadLetterStore(session_factory)
        consumer = FakeConsumer()
        message = on_the_wire(_a_v2_opening())

        outcome = _delivery(handler.handle, store).deliver(consumer, _kafka_message(5, message))

        assert outcome is Outcome.DEAD_LETTERED
        assert (consumer.commits, consumer.sought) == (1, [])
        assert read_row(
            engine,
            "SELECT failure, reason, attempts, value, replay_attempts FROM dead_letter_events",
            {},
        ) == ("UNPROCESSABLE", WHY, 1, message.decode("utf-8"), 0)
        assert (count(engine, "ledger_accounts"), count(engine, "processed_events")) == (0, 0)

    def test_an_event_with_a_status_the_ledger_does_not_know_is_dead_lettered_at_once(
        self, session_factory, engine
    ):
        """Refused by the handler itself, as a status Account Service may add one day."""
        (handler,) = _handlers(session_factory, AccountLifecycleHandler)
        store = SqlAlchemyDeadLetterStore(session_factory)
        bank_account = uuid4()
        handler.handle(json.loads(on_the_wire(account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))))
        message = on_the_wire(
            account_status_changed(bank_account, "DORMANT", previous_status="ACTIVE", occurred_at=at(30))
        )
        consumer = FakeConsumer()

        outcome = _delivery(handler.handle, store, max_attempts=1).deliver(
            consumer, _kafka_message(6, message)
        )

        assert outcome is Outcome.DEAD_LETTERED
        assert (consumer.commits, consumer.sought) == (1, [])
        assert read_row(engine, "SELECT failure, reason, attempts FROM dead_letter_events", {}) == (
            "UNPROCESSABLE",
            "MalformedEventError: malformed event: payload field 'new_status' is not a status"
            " Account Service has: 'DORMANT'",
            1,
        )
        assert _status(engine, ALICES_NUMBER) == "PENDING_ACTIVATION"  # nothing of it was applied

    def test_a_message_that_keeps_failing_is_kept_after_the_last_attempt(
        self, session_factory, engine
    ):
        store = SqlAlchemyDeadLetterStore(session_factory)
        message = on_the_wire(account_opened(uuid4(), CAROLS_NUMBER, occurred_at=at(0)))

        def database_is_down(event) -> None:
            raise ConnectionError("database connection lost")

        delivery = _delivery(database_is_down, store, max_attempts=3)
        consumer = FakeConsumer()
        for _ in range(2):
            assert delivery.deliver(consumer, _kafka_message(9, message)) is Outcome.RETRY
        assert (consumer.commits, count(engine, "dead_letter_events")) == (0, 0)  # not yet

        assert delivery.deliver(consumer, _kafka_message(9, message)) is Outcome.DEAD_LETTERED

        assert (consumer.commits, consumer.sought) == (1, [9, 9])
        assert read_row(
            engine, "SELECT failure, reason, attempts FROM dead_letter_events", {}
        ) == ("RETRIES_EXHAUSTED", "ConnectionError: database connection lost", 3)

    def test_a_kept_message_delivered_again_is_recognised_and_not_kept_twice(
        self, session_factory, engine
    ):
        (handler,) = _handlers(session_factory, AccountLifecycleHandler)
        store = SqlAlchemyDeadLetterStore(session_factory)
        message = on_the_wire(_a_v2_opening())
        delivery = _delivery(handler.handle, store)

        assert delivery.deliver(FakeConsumer(), _kafka_message(5, message)) is Outcome.DEAD_LETTERED
        assert delivery.deliver(FakeConsumer(), _kafka_message(5, message)) is Outcome.DEAD_LETTERED

        assert count(engine, "dead_letter_events") == 1


class TestRecovery:
    def test_an_event_a_newer_producer_sent_waits_and_is_applied_once_the_ledger_speaks_its_version(
        self, session_factory, engine
    ):
        old, upgraded = _handlers(session_factory, AccountLifecycleHandler, ALedgerThatSpeaksVersion2)
        store = SqlAlchemyDeadLetterStore(session_factory)
        message = on_the_wire(_a_v2_opening())
        outcome = _delivery(old.handle, store).deliver(FakeConsumer(), _kafka_message(5, message))
        assert outcome is Outcome.DEAD_LETTERED
        (kept,) = store.pending(10)

        before = ReplayDeadLettersHandler(store, old.handle).replay()
        after = ReplayDeadLettersHandler(store, upgraded.handle).replay()

        assert (before, after) == (ReplayReport(replayed=0, still_waiting=1), ReplayReport(replayed=1, still_waiting=0))
        assert _status(engine, ALICES_NUMBER) == "PENDING_ACTIVATION"
        assert (count(engine, "outbox_events"), count(engine, "processed_events")) == (1, 1)
        assert _kept_row(engine, kept.event_id)[4:] == (2, True, None)
        assert store.pending(10) == ()

    def test_an_event_whose_handling_kept_failing_is_applied_by_a_replay(
        self, session_factory, engine
    ):
        """The database was down for longer than the delivery waits."""
        (handler,) = _handlers(session_factory, AccountLifecycleHandler)
        store = SqlAlchemyDeadLetterStore(session_factory)
        message = on_the_wire(account_opened(uuid4(), CAROLS_NUMBER, occurred_at=at(0)))

        def database_is_down(event) -> None:
            raise ConnectionError("database connection lost")

        outcome = _delivery(database_is_down, store, max_attempts=1).deliver(
            FakeConsumer(), _kafka_message(9, message)
        )
        assert outcome is Outcome.DEAD_LETTERED
        assert count(engine, "ledger_accounts") == 0

        report = ReplayDeadLettersHandler(store, handler.handle).replay()

        assert report == ReplayReport(replayed=1, still_waiting=0)
        assert _status(engine, CAROLS_NUMBER) == "PENDING_ACTIVATION"
        assert (count(engine, "outbox_events"), count(engine, "processed_events")) == (1, 1)

    def test_an_effect_that_landed_before_its_dead_letter_is_not_made_twice(
        self, session_factory, engine
    ):
        """The handler committed, and what failed came after: the inbox knows the event."""
        (handler,) = _handlers(session_factory, AccountLifecycleHandler)
        store = SqlAlchemyDeadLetterStore(session_factory)
        message = on_the_wire(account_opened(uuid4(), ALICES_NUMBER, occurred_at=at(0)))

        def applied_then_failed(event) -> None:
            handler.handle(event)
            raise RuntimeError("lost after the effect")

        outcome = _delivery(applied_then_failed, store, max_attempts=1).deliver(
            FakeConsumer(), _kafka_message(3, message)
        )
        assert outcome is Outcome.DEAD_LETTERED
        assert count(engine, "ledger_accounts") == 1

        report = ReplayDeadLettersHandler(store, handler.handle).replay()

        assert report == ReplayReport(replayed=1, still_waiting=0)
        assert (
            count(engine, "ledger_accounts"),
            count(engine, "outbox_events"),
            count(engine, "processed_events"),
        ) == (1, 1, 1)
