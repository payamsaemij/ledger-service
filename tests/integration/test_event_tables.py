"""The event tables against real PostgreSQL.

The unit tests drive the event use cases through in-memory fakes; these
show the tables behind them do what the fakes promise. An inbox row is
remembered once, an outbox row keeps its order and is stamped published
once, a deferred event waits and is applied once — each of them written
with the transaction it belongs to or not at all — and the database itself
refuses the rewrites the application never makes.
"""

import uuid
from datetime import UTC, datetime

import pytest

from app.infrastructure.db.repositories.outbox_event import SqlAlchemyEventOutbox
from app.infrastructure.logging import span_open
from tests.support.database import count
from tests.support.events import A_TRACE_PARENT
from tests.support.schema import (
    expect_constraint,
    expect_trigger,
    read_row,
    write,
)
from tests.support.tracing import Kept

HANDLER = "ledger.account-lifecycle"

_INSERT_OUTBOX = (
    "INSERT INTO outbox_events (event_id, event_type, aggregate_id, payload)"
    " VALUES (:id, :type, :aggregate, :payload)"
)
_INSERT_PROCESSED = (
    "INSERT INTO processed_events (event_id, handler_name, note) VALUES (:id, :handler, :note)"
)
_INSERT_DEFERRED = (
    "INSERT INTO deferred_account_events (event_id, account_id, occurred_at, payload)"
    " VALUES (:id, :account, :occurred, :payload)"
)
_INSERT_DEFERRED_NOTED = (
    "INSERT INTO deferred_account_events (event_id, account_id, occurred_at, payload, note)"
    " VALUES (:id, :account, :occurred, :payload, 'not yet applied')"
)


def _at(second: int) -> datetime:
    return datetime(2026, 1, 1, 12, 0, second, tzinfo=UTC)


def _outbox_row(**overrides) -> dict:
    return {
        "id": uuid.uuid4(),
        "type": "ledger.account.provisioned",
        "aggregate": uuid.uuid4(),
        "payload": '{"account_number": "901019700101123456"}',
        **overrides,
    }




class TestTheInbox:
    def test_an_event_is_remembered_once(self, uow_factory, engine):
        event_id = uuid.uuid4()
        with uow_factory() as uow:
            first = uow.inbox.record(event_id, handler_name=HANDLER, note="provisioned")
            uow.commit()
        with uow_factory() as uow:
            redelivered = uow.inbox.record(event_id, handler_name=HANDLER)
            uow.rollback()

        assert (first, redelivered) == (True, False)
        assert read_row(
            engine,
            "SELECT handler_name, note FROM processed_events WHERE event_id = :id",
            {"id": event_id},
        ) == (HANDLER, "provisioned")

    def test_a_rolled_back_transaction_forgets_the_event(self, uow_factory, engine):
        event_id = uuid.uuid4()
        with uow_factory() as uow:
            uow.inbox.record(event_id, handler_name=HANDLER)
            uow.rollback()

        assert count(engine, "processed_events") == 0
        with uow_factory() as uow:
            assert uow.inbox.record(event_id, handler_name=HANDLER) is True
            uow.rollback()

    def test_an_event_id_is_remembered_by_one_handler_only(self, engine):
        event_id = uuid.uuid4()
        write(engine, _INSERT_PROCESSED, {"id": event_id, "handler": "one", "note": None})

        expect_constraint(
            engine,
            _INSERT_PROCESSED,
            {"id": event_id, "handler": "two", "note": None},
            "UniqueViolation",
            "pk_processed_events",
        )

    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE processed_events SET note = 'rewritten'",
            "UPDATE processed_events SET handler_name = 'someone else'",
            "DELETE FROM processed_events",
        ],
    )
    def test_the_inbox_is_history_and_is_never_rewritten(self, engine, statement):
        write(engine, _INSERT_PROCESSED, {"id": uuid.uuid4(), "handler": HANDLER, "note": None})

        expect_trigger(engine, statement, {}, "processed_events is immutable")

        assert count(engine, "processed_events") == 1



def _three_events(uow_factory, session_factory) -> list:
    """Three events written in one transaction, as the publisher sees them."""
    with uow_factory() as uow:
        for number in (1, 2, 3):
            uow.events.record("ledger.account.provisioned", uuid.uuid4(), {"n": number})
        uow.commit()
    return SqlAlchemyEventOutbox(session_factory).fetch_unpublished(10)


def _state_of(engine, event_id) -> tuple:
    """(attempts, published_at, abandoned, last_error) of one outbox row."""
    return read_row(
        engine,
        "SELECT publish_attempts, published_at, abandoned_at IS NOT NULL, last_error"
        " FROM outbox_events WHERE event_id = :id",
        {"id": event_id},
    )


class TestTheOutbox:
    def test_events_are_published_in_the_order_they_were_written(self, uow_factory, session_factory):
        """All three were written in one transaction, so they share a
        ``created_at``: the database numbers them to keep their order."""
        with uow_factory() as uow:
            uow.events.record("ledger.account.provisioned", uuid.uuid4(), {"n": 1})
            uow.events.record("ledger.account.provisioning_failed", uuid.uuid4(), {"n": 2})
            uow.events.record("ledger.account.provisioned", uuid.uuid4(), {"n": 3})
            uow.commit()

        pending = SqlAlchemyEventOutbox(session_factory).fetch_unpublished(2)

        assert [(event.event_type, dict(event.payload)) for event in pending] == [
            ("ledger.account.provisioned", {"n": 1}),
            ("ledger.account.provisioning_failed", {"n": 2}),
        ]
        assert [event.publish_attempts for event in pending] == [0, 0]

    def test_the_row_id_is_the_event_id_the_world_will_see(self, uow_factory, session_factory, engine):
        """Minted when the row is written: a retried publish is never a new event."""
        with uow_factory() as uow:
            uow.events.record("ledger.account.provisioned", uuid.uuid4(), {})
            uow.commit()

        (pending,) = SqlAlchemyEventOutbox(session_factory).fetch_unpublished(10)

        assert read_row(engine, "SELECT event_id FROM outbox_events", {}) == (pending.event_id,)

    def test_an_event_keeps_the_trace_it_was_recorded_in_and_the_publisher_sees_it(
        self, uow_factory, session_factory
    ):
        """Read before the row's own statement runs: it is the trace of the one
        that recorded the event, and not a span of the statement."""
        kept = Kept()
        with kept.tracing.tracer.start_as_current_span("a request"):
            inside = span_open()
            with uow_factory() as uow:
                uow.events.record("ledger.account.provisioned", uuid.uuid4(), {"n": 1})
                uow.commit()
        with uow_factory() as uow:  # outside every span: a pass of the service's own
            uow.events.record("ledger.account.provisioned", uuid.uuid4(), {"n": 2})
            uow.commit()

        in_a_trace, outside = SqlAlchemyEventOutbox(session_factory).fetch_unpublished(10)

        assert in_a_trace.trace_parent is not None
        _, trace_id, span_id, flags = in_a_trace.trace_parent.split("-")
        # The request's trace and the request's span; and sampled, whatever else the flags say.
        assert (trace_id, span_id, int(flags, 16) & 1) == (*inside, 1)
        assert outside.trace_parent is None

    def test_an_event_s_trace_is_written_once_with_it(self, engine):
        """Part of what the event says: the guard refuses to see it rewritten, as the rest."""
        write(engine, _INSERT_OUTBOX, _outbox_row())

        assert read_row(engine, "SELECT trace_parent FROM outbox_events", {}) == (None,)

        expect_trigger(
            engine,
            "UPDATE outbox_events SET trace_parent = :trace",
            {"trace": A_TRACE_PARENT},
            "says what it says",
        )

    def test_a_published_event_is_not_fetched_again_and_is_stamped_once(
        self, uow_factory, session_factory, engine
    ):
        with uow_factory() as uow:
            uow.events.record("ledger.account.provisioned", uuid.uuid4(), {})
            uow.commit()
        outbox = SqlAlchemyEventOutbox(session_factory)
        (pending,) = outbox.fetch_unpublished(10)

        outbox.mark_published(pending.event_id)
        stamp = read_row(
            engine,
            "SELECT published_at FROM outbox_events WHERE event_id = :id",
            {"id": pending.event_id},
        )
        outbox.mark_published(pending.event_id)

        assert stamp[0] is not None
        assert read_row(
            engine,
            "SELECT published_at FROM outbox_events WHERE event_id = :id",
            {"id": pending.event_id},
        ) == stamp
        assert outbox.fetch_unpublished(10) == []

    def test_a_failed_publish_is_counted_and_the_event_stays_to_retry(
        self, uow_factory, session_factory, engine
    ):
        with uow_factory() as uow:
            uow.events.record("ledger.account.provisioned", uuid.uuid4(), {})
            uow.commit()
        outbox = SqlAlchemyEventOutbox(session_factory)
        (pending,) = outbox.fetch_unpublished(10)

        outbox.record_failure(pending.event_id, "broker down")
        outbox.record_failure(pending.event_id, "broker went away")

        assert read_row(
            engine,
            "SELECT publish_attempts, published_at, abandoned_at, last_error"
            " FROM outbox_events WHERE event_id = :id",
            {"id": pending.event_id},
        ) == (2, None, None, "broker went away")
        assert [retry.publish_attempts for retry in outbox.fetch_unpublished(10)] == [2]

    def test_an_event_the_broker_will_never_take_is_set_aside_and_left_out_of_the_scan(
        self, uow_factory, session_factory, engine
    ):
        first, refused, later = _three_events(uow_factory, session_factory)
        outbox = SqlAlchemyEventOutbox(session_factory)

        outbox.abandon(refused.event_id, "the broker refused the record")

        assert [event.event_id for event in outbox.fetch_unpublished(10)] == [
            first.event_id,
            later.event_id,
        ]
        assert _state_of(engine, refused.event_id) == (1, None, True, "the broker refused the record")

    def test_an_abandoned_event_is_published_once_it_is_requeued(self, uow_factory, session_factory):
        first, refused, later = _three_events(uow_factory, session_factory)
        outbox = SqlAlchemyEventOutbox(session_factory)
        outbox.abandon(refused.event_id, "the broker refused the record")
        for published in (first, later):
            outbox.mark_published(published.event_id)
        assert outbox.fetch_unpublished(10) == []  # the abandoned one does not wait

        assert outbox.requeue_abandoned() == 1

        (waiting,) = outbox.fetch_unpublished(10)
        assert (waiting.event_id, waiting.publish_attempts) == (refused.event_id, 1)
        outbox.mark_published(refused.event_id)
        assert (outbox.fetch_unpublished(10), outbox.requeue_abandoned()) == ([], 0)

    def test_a_published_event_is_never_set_aside(self, uow_factory, session_factory, engine):
        (only, *_) = _three_events(uow_factory, session_factory)[:1]
        outbox = SqlAlchemyEventOutbox(session_factory)
        outbox.mark_published(only.event_id)
        published_at = _state_of(engine, only.event_id)[1]

        outbox.abandon(only.event_id, "too late")
        outbox.record_failure(only.event_id, "too late")

        assert _state_of(engine, only.event_id) == (0, published_at, False, None)

    def test_an_abandoned_event_is_still_the_ledger_record_and_is_never_deleted(self, engine):
        write(engine, _INSERT_OUTBOX, _outbox_row())
        write(engine, "UPDATE outbox_events SET abandoned_at = now(), last_error = 'refused'", {})

        expect_trigger(engine, "DELETE FROM outbox_events", {}, "was never published")
        expect_trigger(
            engine,
            "UPDATE outbox_events SET abandoned_at = NULL, payload = '{}'",
            {},
            "says what it says",
        )
        assert count(engine, "outbox_events") == 1

    def test_an_event_is_never_published_and_abandoned_both(self, engine):
        write(engine, _INSERT_OUTBOX, _outbox_row())

        expect_constraint(
            engine,
            "UPDATE outbox_events SET published_at = now(), abandoned_at = now(), last_error = 'x'",
            {},
            "CheckViolation",
            "ck_outbox_events_not_published_and_abandoned",
        )

    def test_an_abandoned_event_says_why(self, engine):
        write(engine, _INSERT_OUTBOX, _outbox_row())

        expect_constraint(
            engine,
            "UPDATE outbox_events SET abandoned_at = now()",
            {},
            "CheckViolation",
            "ck_outbox_events_abandoned_says_why",
        )


class TestDeferredEvents:
    def _event(self, account_id: uuid.UUID, second: int, **overrides) -> dict:
        return {
            "id": uuid.uuid4(),
            "account": account_id,
            "occurred": _at(second),
            "payload": "{}",
            **overrides,
        }

    def test_events_wait_for_their_account_in_the_order_they_happened(self, uow_factory):
        account, elsewhere = uuid.uuid4(), uuid.uuid4()
        later, sooner, other = (
            self._event(account, 9),
            self._event(account, 5),
            self._event(elsewhere, 1),
        )
        with uow_factory() as uow:
            uow.deferred.add(
                later["id"], account_id=account, occurred_at=later["occurred"], payload={"n": 2}
            )
            uow.deferred.add(
                other["id"], account_id=elsewhere, occurred_at=other["occurred"], payload={"n": 0}
            )
            uow.deferred.add(
                sooner["id"], account_id=account, occurred_at=sooner["occurred"], payload={"n": 1}
            )
            uow.commit()

        with uow_factory() as uow:
            waiting = uow.deferred.waiting_for(account)
            uow.rollback()

        assert [(event.event_id, event.occurred_at, dict(event.payload)) for event in waiting] == [
            (sooner["id"], _at(5), {"n": 1}),
            (later["id"], _at(9), {"n": 2}),
        ]

    def test_an_applied_event_stops_waiting_and_is_stamped_once(self, uow_factory, engine):
        event_id, account = uuid.uuid4(), uuid.uuid4()
        with uow_factory() as uow:
            uow.deferred.add(event_id, account_id=account, occurred_at=_at(1), payload={})
            uow.commit()
        with uow_factory() as uow:
            uow.deferred.mark_applied(event_id, note="applied when the account opened")
            uow.commit()
        stamp = read_row(
            engine,
            "SELECT applied_at, note FROM deferred_account_events WHERE event_id = :id",
            {"id": event_id},
        )

        with uow_factory() as uow:
            uow.deferred.mark_applied(event_id, note="a second stamp")
            still_waiting = uow.deferred.waiting_for(account)
            uow.commit()

        assert stamp[0] is not None and stamp[1] == "applied when the account opened"
        assert read_row(
            engine,
            "SELECT applied_at, note FROM deferred_account_events WHERE event_id = :id",
            {"id": event_id},
        ) == stamp
        assert still_waiting == ()

    def test_an_event_is_deferred_with_its_transaction_or_not_at_all(self, uow_factory, engine):
        with uow_factory() as uow:
            uow.deferred.add(uuid.uuid4(), account_id=uuid.uuid4(), occurred_at=_at(1), payload={})
            uow.rollback()

        assert count(engine, "deferred_account_events") == 0

    def test_a_note_is_written_only_when_the_event_is_applied(self, engine):
        expect_constraint(
            engine,
            _INSERT_DEFERRED_NOTED,
            {"id": uuid.uuid4(), "account": uuid.uuid4(), "occurred": _at(1), "payload": "{}"},
            "CheckViolation",
            "ck_deferred_account_events_noted_when_applied",
        )

    def test_an_event_cannot_be_applied_before_it_arrived(self, engine):
        expect_constraint(
            engine,
            "INSERT INTO deferred_account_events"
            " (event_id, account_id, occurred_at, applied_at)"
            " VALUES (:id, :account, :occurred, now() - interval '1 day')",
            {"id": uuid.uuid4(), "account": uuid.uuid4(), "occurred": _at(1)},
            "CheckViolation",
            "ck_deferred_account_events_applied_after_receipt",
        )

    def test_the_event_cannot_be_deleted(self, engine):
        event = self._event(uuid.uuid4(), 1)
        write(engine, _INSERT_DEFERRED, event)

        expect_trigger(engine, "DELETE FROM deferred_account_events", {}, "never deleted")

        assert count(engine, "deferred_account_events") == 1

    def test_what_the_event_says_cannot_be_rewritten(self, engine):
        write(engine, _INSERT_DEFERRED, self._event(uuid.uuid4(), 1))

        expect_trigger(
            engine,
            "UPDATE deferred_account_events SET payload = '{\"new_status\": \"ACTIVE\"}'",
            {},
            "says what it says",
        )

    def test_the_event_changes_only_by_being_applied(self, engine):
        write(engine, _INSERT_DEFERRED, self._event(uuid.uuid4(), 1))

        expect_trigger(
            engine,
            "UPDATE deferred_account_events SET note = 'not yet'",
            {},
            "changes only by being applied",
        )

    def test_an_applied_event_cannot_change_again(self, uow_factory, engine):
        event_id = uuid.uuid4()
        with uow_factory() as uow:
            uow.deferred.add(event_id, account_id=uuid.uuid4(), occurred_at=_at(1), payload={})
            uow.commit()
        with uow_factory() as uow:
            uow.deferred.mark_applied(event_id, note="applied")
            uow.commit()

        expect_trigger(
            engine, "UPDATE deferred_account_events SET note = 'rewritten'", {}, "already applied"
        )
