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
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.domain.ledger import (
    AccountReference,
    LedgerAccount,
    LedgerAccountStatus,
    default_chart,
)
from app.infrastructure.db.repositories.events import SqlAlchemyEventOutbox
from tests.support.database import count
from tests.support.schema import expect_constraint, expect_trigger, write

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


def _row(engine, statement: str, params: dict) -> tuple:
    with engine.connect() as connection:
        return tuple(connection.execute(text(statement), params).one())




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
        assert _row(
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

        assert _row(engine, "SELECT event_id FROM outbox_events", {}) == (pending.event_id,)

    def test_a_published_event_is_not_fetched_again_and_is_stamped_once(
        self, uow_factory, session_factory, engine
    ):
        with uow_factory() as uow:
            uow.events.record("ledger.account.provisioned", uuid.uuid4(), {})
            uow.commit()
        outbox = SqlAlchemyEventOutbox(session_factory)
        (pending,) = outbox.fetch_unpublished(10)

        outbox.mark_published(pending.event_id)
        stamp = _row(
            engine,
            "SELECT published_at FROM outbox_events WHERE event_id = :id",
            {"id": pending.event_id},
        )
        outbox.mark_published(pending.event_id)

        assert stamp[0] is not None
        assert _row(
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

        outbox.record_failure(pending.event_id)
        outbox.record_failure(pending.event_id)

        assert _row(
            engine,
            "SELECT publish_attempts, published_at FROM outbox_events WHERE event_id = :id",
            {"id": pending.event_id},
        ) == (2, None)
        assert [retry.publish_attempts for retry in outbox.fetch_unpublished(10)] == [2]

    def test_an_event_is_announced_with_its_transaction_or_not_at_all(self, uow_factory, engine):
        with uow_factory() as uow:
            uow.events.record("ledger.account.provisioned", uuid.uuid4(), {})
            uow.rollback()

        assert count(engine, "outbox_events") == 0

    def test_an_event_is_announced_under_one_id_only(self, engine):
        row = _outbox_row()
        write(engine, _INSERT_OUTBOX, row)

        expect_constraint(
            engine, _INSERT_OUTBOX, {**row, "type": "ledger.account.provisioning_failed"},
            "UniqueViolation", "uq_outbox_events_event_id",
        )

    def test_what_an_event_says_cannot_be_rewritten(self, engine):
        write(engine, _INSERT_OUTBOX, _outbox_row())

        expect_trigger(
            engine,
            "UPDATE outbox_events SET payload = '{\"account_number\": \"changed\"}'",
            {},
            "outbox event",
        )

    def test_an_event_cannot_be_deleted_before_it_is_published(self, engine):
        write(engine, _INSERT_OUTBOX, _outbox_row())

        expect_trigger(engine, "DELETE FROM outbox_events", {}, "was never published")

        assert count(engine, "outbox_events") == 1

    def test_publication_is_never_taken_back_or_moved(self, engine):
        write(engine, _INSERT_OUTBOX, _outbox_row())
        write(engine, "UPDATE outbox_events SET published_at = now()", {})

        expect_trigger(engine, "UPDATE outbox_events SET published_at = NULL", {}, "already published")
        expect_trigger(engine, "UPDATE outbox_events SET published_at = now()", {}, "already published")

    def test_publish_attempts_never_count_down(self, engine):
        write(engine, _INSERT_OUTBOX, _outbox_row())
        write(engine, "UPDATE outbox_events SET publish_attempts = 2", {})

        expect_trigger(
            engine, "UPDATE outbox_events SET publish_attempts = 1", {}, "never counted down"
        )

    def test_publish_attempts_cannot_be_negative(self, engine):
        row = _outbox_row()
        statement = (
            "INSERT INTO outbox_events (event_id, event_type, aggregate_id, publish_attempts)"
            " VALUES (:id, :type, :aggregate, -1)"
        )

        expect_constraint(
            engine,
            statement,
            row,
            "CheckViolation",
            "ck_outbox_events_attempts_non_negative",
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
        stamp = _row(
            engine,
            "SELECT applied_at, note FROM deferred_account_events WHERE event_id = :id",
            {"id": event_id},
        )

        with uow_factory() as uow:
            uow.deferred.mark_applied(event_id, note="a second stamp")
            still_waiting = uow.deferred.waiting_for(account)
            uow.commit()

        assert stamp[0] is not None and stamp[1] == "applied when the account opened"
        assert _row(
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



class TestOneLedgerAccountPerBankAccount:
    def test_a_bank_account_cannot_get_a_second_ledger_account(self, uow_factory):
        bank_account_id = uuid.uuid4()

        def provision(number: str) -> None:
            with uow_factory() as uow:
                uow.accounts.add(
                    LedgerAccount.provision(
                        AccountReference(number), default_chart(), bank_account_id=bank_account_id
                    )
                )
                uow.commit()

        provision("901019700101123456")
        with pytest.raises(IntegrityError) as excinfo:
            provision("902019850522678907")

        assert excinfo.value.orig.diag.constraint_name == "uq_ledger_accounts_bank_account_id"


class TestTheAccountOfAnEventIsFound:
    def test_a_bank_account_is_found_by_its_id(self, uow_factory):
        bank_account_id = uuid.uuid4()
        reference = AccountReference("903019700101123459")
        with uow_factory() as uow:
            uow.accounts.add(
                LedgerAccount.provision(reference, default_chart(), bank_account_id=bank_account_id)
            )
            uow.commit()

        with uow_factory() as uow:
            found = uow.accounts.reference_of_bank_account(bank_account_id)
            unknown = uow.accounts.reference_of_bank_account(uuid.uuid4())
            uow.rollback()

        assert (found, unknown) == (reference, None)

    def test_the_lookup_locks_and_loads_nothing(self, uow_factory):
        """Finding the account is not loading it: a change must load it again, under its lock."""
        bank_account_id = uuid.uuid4()
        reference = AccountReference("903019700101123459")
        with uow_factory() as uow:
            uow.accounts.add(
                LedgerAccount.provision(reference, default_chart(), bank_account_id=bank_account_id)
            )
            uow.commit()

        with uow_factory() as uow:
            found = uow.accounts.reference_of_bank_account(bank_account_id)
            assert found == reference
            with pytest.raises(ValueError, match="was not loaded through this unit"):
                uow.accounts.save(
                    LedgerAccount.provision(
                        found, default_chart(), bank_account_id=bank_account_id
                    )
                )
            uow.rollback()

    def test_after_the_lookup_the_account_is_locked_and_changed_as_usual(
        self, uow_factory, engine
    ):
        bank_account_id = uuid.uuid4()
        reference = AccountReference("903019700101123459")
        with uow_factory() as uow:
            uow.accounts.add(
                LedgerAccount.provision(reference, default_chart(), bank_account_id=bank_account_id)
            )
            uow.commit()

        with uow_factory() as uow:
            found = uow.accounts.reference_of_bank_account(bank_account_id)
            account = uow.accounts.get_locked({found})[found]
            uow.accounts.save(account.status_changed(LedgerAccountStatus.FROZEN, changed_at=_at(1)))
            uow.commit()

        assert _row(
            engine, "SELECT status FROM ledger_accounts WHERE reference = :reference", {"reference": str(reference)}
        ) == ("FROZEN",)
