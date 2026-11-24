"""What the database refuses for reservations and the reserved amount.

The application should never write any of this. These tests pin the second
line of defence, so that a bug (or a hand-written UPDATE) cannot corrupt a
hold or an account's availability:

- CHECK constraints on the shape of a hold and of its history;
- the triggers that keep a hold's terms, an ended hold, and the whole
  history unchangeable;
- the account's floor constraint once holds are counted;
- the foreign keys that are checked at COMMIT, so the order of the
  statements inside a transaction cannot decide whether it succeeds.

Rows are written with raw SQL on purpose: the domain would refuse to build
most of them, which is exactly what must not be relied on alone. Every
test starts with Alice funded with 1,000 through the journal.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from app.application.ledger.balances import RebuildBalancesHandler
from app.application.ledger.reservations import ReserveFundsCommand, ReserveFundsHandler
from app.domain.ledger import Money, OperationId
from app.domain.ledger.currency import Currency
from tests.support.database import count
from tests.support.ledger import ALICE, BOB
from tests.support.world import open_world

_NOW = datetime.now(UTC)
_IN_AN_HOUR = _NOW + timedelta(hours=1)

_INSERT_HOLD = (
    "INSERT INTO reservations (reservation_id, account_reference, operation_id,"
    " request_fingerprint, currency, amount, status, expires_at, created_at, ended_at,"
    " captured_amount, journal_entry_id, reason, reference)"
    " VALUES (:id, :account, :operation, :fingerprint, 'IRR', :amount, :status,"
    " :expires_at, now(), :ended_at, :captured_amount, :journal_entry_id,"
    " :reason, :reference)"
)
_INSERT_RECORD = (
    "INSERT INTO reservation_status_history (reservation_id, account_reference,"
    " from_status, to_status, amount, changed_at, reason)"
    " VALUES (:id, :account, :from_status, :to_status, :amount, now(), :reason)"
)


@pytest.fixture(autouse=True)
def _funded_alice(uow_factory) -> None:
    open_world(uow_factory)  # Alice 1,000; Bob, Fee and the rest at zero


def _write(engine, statement: str, params: dict) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement), params)


def _hold_params(**overrides) -> dict:
    params = {
        "id": uuid.uuid4(),
        "account": str(ALICE),
        "operation": f"hold-{uuid.uuid4()}",
        "fingerprint": "a" * 64,
        "amount": 100,
        "status": "ACTIVE",
        "expires_at": _IN_AN_HOUR,
        "ended_at": None,
        "captured_amount": None,
        "journal_entry_id": None,
        "reason": "card authorisation",
        "reference": "transfer-42",
    }
    params.update(overrides)
    return params


def _record_params(hold: dict, **overrides) -> dict:
    params = {
        "id": hold["id"],
        "account": str(ALICE),
        "from_status": None,
        "to_status": "ACTIVE",
        "amount": 100,
        "reason": None,
    }
    params.update(overrides)
    return params


def _refused(
    engine, statement: str, params: dict, constraint: str, error: str = "CheckViolation"
) -> None:
    """The statement must fail on exactly one named constraint."""
    with pytest.raises(IntegrityError) as excinfo:
        _write(engine, statement, params)
    assert excinfo.value.orig.__class__.__name__ == error
    assert excinfo.value.orig.diag.constraint_name == constraint


def _refused_by_trigger(engine, statement: str, params: dict, message: str) -> None:
    """The statement must be refused by a trigger whose text says why."""
    with pytest.raises(ProgrammingError) as excinfo:
        _write(engine, statement, params)
    assert excinfo.value.orig.__class__.__name__ == "RaiseException"
    assert message in str(excinfo.value.orig)


def _reserved(engine) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text("SELECT reserved FROM ledger_accounts WHERE reference = :account"),
                {"account": str(ALICE)},
            ).scalar_one()
        )


def _status_of(engine, hold_id: uuid.UUID) -> str:
    with engine.connect() as connection:
        return str(
            connection.execute(
                text("SELECT status FROM reservations WHERE reservation_id = :id"),
                {"id": hold_id},
            ).scalar_one()
        )


class TestTheShapeOfAHold:
    def test_a_hold_must_hold_a_positive_amount(self, engine) -> None:
        _refused(engine, _INSERT_HOLD, _hold_params(amount=0), "ck_reservations_amount_positive")

    def test_a_hold_has_one_of_the_four_statuses(self, engine) -> None:
        # Ended, so that only the status itself is wrong.
        _refused(
            engine,
            _INSERT_HOLD,
            _hold_params(status="PENDING", ended_at=_NOW),
            "ck_reservations_status_values",
        )

    def test_an_active_hold_has_not_ended(self, engine) -> None:
        _refused(
            engine,
            _INSERT_HOLD,
            _hold_params(ended_at=_NOW),
            "ck_reservations_ended_iff_not_active",
        )

    def test_an_ended_hold_says_when(self, engine) -> None:
        _refused(
            engine,
            _INSERT_HOLD,
            _hold_params(status="RELEASED", ended_at=None),
            "ck_reservations_ended_iff_not_active",
        )

    @pytest.mark.parametrize("captured", [None, 0, 101])
    def test_a_capture_took_more_than_nothing_and_at_most_the_hold(
        self, engine, captured: int | None
    ) -> None:
        _refused(
            engine,
            _INSERT_HOLD,
            _hold_params(
                status="CAPTURED",
                ended_at=_NOW,
                captured_amount=captured,
                journal_entry_id=uuid.uuid4(),
            ),
            "ck_reservations_outcome_matches_status",
        )

    def test_a_capture_points_at_its_journal_entry(self, engine) -> None:
        _refused(
            engine,
            _INSERT_HOLD,
            _hold_params(status="CAPTURED", ended_at=_NOW, captured_amount=100),
            "ck_reservations_outcome_matches_status",
        )

    @pytest.mark.parametrize("status", ["RELEASED", "EXPIRED"])
    def test_a_hold_that_took_nothing_says_so(self, engine, status: str) -> None:
        ended = _hold_params(status=status, ended_at=_NOW)
        _refused(
            engine,
            _INSERT_HOLD,
            {**ended, "captured_amount": 10},
            "ck_reservations_outcome_matches_status",
        )
        _refused(
            engine,
            _INSERT_HOLD,
            {**ended, "journal_entry_id": uuid.uuid4()},
            "ck_reservations_outcome_matches_status",
        )

    def test_a_hold_expires_after_it_is_placed(self, engine) -> None:
        _refused(
            engine,
            _INSERT_HOLD,
            _hold_params(expires_at=_NOW - timedelta(hours=1)),
            "ck_reservations_expires_after_creation",
        )

    def test_there_is_one_hold_per_creating_operation(self, engine) -> None:
        hold = _hold_params()
        _write(engine, _INSERT_HOLD, hold)

        _refused(
            engine,
            _INSERT_HOLD,
            {**hold, "id": uuid.uuid4()},
            "uq_reservations_operation_id",
            error="UniqueViolation",
        )

    def test_a_hold_that_makes_sense_is_accepted(self, engine) -> None:
        _write(engine, _INSERT_HOLD, _hold_params())

        assert count(engine, "reservations") == 1


class TestTheHistoryOfAHold:
    def test_a_placement_and_an_ending_are_recorded(self, engine) -> None:
        hold = _hold_params()
        _write(engine, _INSERT_HOLD, hold)

        _write(engine, _INSERT_RECORD, _record_params(hold))
        _write(
            engine,
            "UPDATE reservations SET status = 'RELEASED', ended_at = now()"
            " WHERE reservation_id = :id",
            {"id": hold["id"]},
        )
        _write(engine, _INSERT_RECORD, _record_params(hold, from_status="ACTIVE", to_status="RELEASED"))

        assert count(engine, "reservation_status_history") == 2

    def test_a_record_can_only_describe_a_real_change(self, engine) -> None:
        """A record goes from "placed" to ACTIVE, or from ACTIVE to an end;
        nothing else is a change."""
        hold = _hold_params()
        _write(engine, _INSERT_HOLD, hold)

        _refused(
            engine,
            _INSERT_RECORD,
            _record_params(hold, to_status="RELEASED"),  # nothing goes from placed to released
            "ck_reservation_status_history_legal_transition",
        )
        _refused(
            engine,
            _INSERT_RECORD,
            _record_params(hold, from_status="ACTIVE"),  # staying active is not a change
            "ck_reservation_status_history_legal_transition",
        )
        _refused(
            engine,
            _INSERT_RECORD,
            _record_params(hold, from_status="CAPTURED", to_status="RELEASED"),
            "ck_reservation_status_history_legal_transition",
        )

    def test_a_record_names_statuses_the_ledger_knows(self, engine) -> None:
        hold = _hold_params()
        _write(engine, _INSERT_HOLD, hold)

        _refused(
            engine,
            _INSERT_RECORD,
            # From ACTIVE, so that only the new status itself is wrong.
            _record_params(hold, from_status="ACTIVE", to_status="PENDING"),
            "ck_reservation_status_history_to_status_values",
        )
        _refused(
            engine,
            _INSERT_RECORD,
            _record_params(hold, from_status="PENDING"),
            "ck_reservation_status_history_from_status_values",
        )

    def test_the_history_is_never_rewritten_or_deleted(self, engine) -> None:
        hold = _hold_params()
        _write(engine, _INSERT_HOLD, hold)
        _write(engine, _INSERT_RECORD, _record_params(hold, reason="placed"))
        where = "WHERE reservation_id = :id"

        _refused_by_trigger(
            engine,
            f"UPDATE reservation_status_history SET reason = 'rewritten' {where}",
            hold,
            "reservation_status_history is immutable",
        )
        _refused_by_trigger(
            engine, f"DELETE FROM reservation_status_history {where}", hold, "reservation_status_history is immutable"
        )


class TestTheTriggersOnAHold:
    @pytest.mark.parametrize(
        "change",
        [
            "amount = amount + 1",
            "account_reference = 'CASH'",
            "operation_id = 'another-operation'",
            "request_fingerprint = repeat('b', 64)",
            "expires_at = expires_at + interval '1 second'",
            "created_at = created_at - interval '1 second'",
            "reason = 'rewritten'",
            "reference = 'rewritten'",
        ],
    )
    def test_the_terms_of_a_hold_are_insert_only(self, engine, change: str) -> None:
        hold = _hold_params()
        _write(engine, _INSERT_HOLD, hold)

        _refused_by_trigger(
            engine, f"UPDATE reservations SET {change} WHERE reservation_id = :id", hold, "insert-only"
        )

    def test_ending_an_active_hold_is_what_the_trigger_allows(self, engine) -> None:
        hold = _hold_params()
        _write(engine, _INSERT_HOLD, hold)

        _write(
            engine,
            "UPDATE reservations SET status = 'EXPIRED', ended_at = now() WHERE reservation_id = :id",
            hold,
        )

        assert _status_of(engine, hold["id"]) == "EXPIRED"

    @pytest.mark.parametrize("status", ["RELEASED", "EXPIRED"])
    def test_an_ended_hold_cannot_change_again(self, engine, status: str) -> None:
        hold = _hold_params(status=status, ended_at=_NOW)
        _write(engine, _INSERT_HOLD, hold)
        where = "reservation_id = :id"

        _refused_by_trigger(
            engine, f"UPDATE reservations SET status = 'ACTIVE', ended_at = NULL WHERE {where}", hold, "cannot change again"
        )
        _refused_by_trigger(
            engine,
            f"UPDATE reservations SET ended_at = ended_at + interval '1 second' WHERE {where}",
            hold,
            "cannot change again",
        )

    @pytest.mark.parametrize("status", ["ACTIVE", "RELEASED"])
    def test_a_hold_is_never_deleted(self, engine, status: str) -> None:
        hold = _hold_params(status=status, ended_at=_NOW if status != "ACTIVE" else None)
        _write(engine, _INSERT_HOLD, hold)

        _refused_by_trigger(
            engine, "DELETE FROM reservations WHERE reservation_id = :id", hold, "never deleted"
        )


class TestTheReservedAmount:
    def test_a_balance_cannot_drop_below_what_is_held(self, engine) -> None:
        _write(engine, "UPDATE ledger_accounts SET reserved = 400 WHERE reference = :account", {"account": str(ALICE)})

        _refused(
            engine,
            "UPDATE ledger_accounts SET balance = 399 WHERE reference = :account",
            {"account": str(ALICE)},
            "ck_ledger_accounts_balance_above_floor",
        )

    def test_more_cannot_be_held_than_there_is(self, engine) -> None:
        _refused(
            engine,
            "UPDATE ledger_accounts SET reserved = balance + 1 WHERE reference = :account",
            {"account": str(ALICE)},
            "ck_ledger_accounts_balance_above_floor",
        )

    def test_the_reserved_amount_is_never_negative(self, engine) -> None:
        _refused(
            engine,
            "UPDATE ledger_accounts SET reserved = -1 WHERE reference = :account",
            {"account": str(ALICE)},
            "ck_ledger_accounts_reserved_non_negative",
        )

    def test_the_whole_balance_may_be_held(self, engine) -> None:
        _write(engine, "UPDATE ledger_accounts SET reserved = balance WHERE reference = :account", {"account": str(ALICE)})

        assert _reserved(engine) == 1_000


class TestForeignKeysCheckedAtCommit:
    def test_the_order_of_the_statements_inside_a_transaction_does_not_matter(self, engine) -> None:
        hold = _hold_params()

        with engine.begin() as connection:
            # The record of the placement FIRST, the hold it describes SECOND.
            connection.execute(text(_INSERT_RECORD), _record_params(hold))
            connection.execute(text(_INSERT_HOLD), hold)

        assert count(engine, "reservations") == 1
        assert count(engine, "reservation_status_history") == 1

    def test_a_postings_records_may_precede_their_entry(self, engine) -> None:
        entry, posted = uuid.uuid4(), datetime.now(UTC)

        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO posting_operations (operation_id, request_fingerprint,"
                    " recorded_at, journal_entry_id) VALUES (:operation, :fingerprint, now(), :entry)"
                ),
                {"operation": f"post-{uuid.uuid4()}", "fingerprint": "c" * 64, "entry": entry},
            )
            for line_no, (account, direction) in enumerate(
                ((str(ALICE), "DEBIT"), (str(BOB), "CREDIT")), start=1
            ):
                connection.execute(
                    text(
                        "INSERT INTO journal_lines (entry_id, posted_at, line_no,"
                        " account_reference, direction, amount)"
                        " VALUES (:entry, :posted, :line_no, :account, :direction, 100)"
                    ),
                    {
                        "entry": entry,
                        "posted": posted,
                        "line_no": line_no,
                        "account": account,
                        "direction": direction,
                    },
                )
            connection.execute(
                text(
                    "INSERT INTO journal_entries (entry_id, operation_id, currency, posted_at)"
                    " VALUES (:entry, :operation, 'IRR', :posted)"
                ),
                {"entry": entry, "operation": f"entry-{uuid.uuid4()}", "posted": posted},
            )

        with engine.connect() as connection:
            lines = connection.execute(
                text("SELECT count(*) FROM journal_lines WHERE entry_id = :entry"), {"entry": entry}
            ).scalar_one()
            records = connection.execute(
                text("SELECT count(*) FROM posting_operations WHERE journal_entry_id = :entry"),
                {"entry": entry},
            ).scalar_one()
        assert (lines, records) == (2, 1)

    def test_a_reference_to_a_row_that_never_appears_is_still_refused(self, engine) -> None:
        with pytest.raises(IntegrityError) as excinfo:
            with engine.begin() as connection:
                # The record of a reservation that is never inserted.
                connection.execute(text(_INSERT_RECORD), _record_params(_hold_params()))

        assert excinfo.value.orig.diag.constraint_name == (
            "fk_reservation_status_history_reservations_reservation_id"
        )


class TestRebuildingTheReservedAmount:
    def test_a_drifted_reserved_amount_is_reported_and_repaired(self, uow_factory, engine) -> None:
        ReserveFundsHandler(uow_factory()).handle(
            ReserveFundsCommand(
                operation_id=OperationId(f"hold-{uuid.uuid4()}"),
                account=ALICE,
                amount=Money(300, Currency.IRR),
                expires_at=_IN_AN_HOUR,
            )
        )
        _write(
            engine,
            "UPDATE ledger_accounts SET reserved = reserved + 500 WHERE reference = :account",
            {"account": str(ALICE)},
        )
        handler = RebuildBalancesHandler(uow_factory())

        (found,) = handler.discrepancies()

        assert (found.projected_reserved, found.per_reservations) == (800, 300)
        assert (found.projected, found.per_journal) == (1_000, 1_000)  # the balance agrees
        assert handler.rebuild() == (found,)
        assert handler.discrepancies() == ()
        assert _reserved(engine) == 300
