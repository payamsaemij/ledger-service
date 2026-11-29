"""Schema-level guarantees against real PostgreSQL.

The domain refuses an invalid posting before the database ever sees it.
These tests cover the second line of defence: what the DATABASE itself
refuses, even when the rows are written with raw SQL — the CHECK
constraints, the foreign keys, the uniques, the immutability triggers and
the commit-time balance guard.
"""

import uuid

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from app.application.ledger.events.ports import Failure
from app.domain.ledger import Direction, LedgerAccountStatus, PostingKind, RejectionReason
from app.infrastructure.db.models import Base
from tests.support.database import count
from tests.support.ledger import ALICE, BOB, operation
from tests.support.schema import expect_constraint, expect_trigger, write

_INSERT_ACCOUNT = (
    "INSERT INTO ledger_accounts (reference, control_code, normal_balance, currency,"
    " balance, min_balance, status)"
    " VALUES (:reference, '2100', 'CREDIT', 'IRR', :balance, :floor, :status)"
)
_INSERT_ENTRY = (
    "INSERT INTO journal_entries (entry_id, operation_id, currency, posted_at)"
    " VALUES (:entry, :operation, 'IRR', now())"
)
_INSERT_ENTRY_OF_A_KIND = (
    "INSERT INTO journal_entries (entry_id, operation_id, currency, posted_at, kind)"
    " VALUES (:entry, :operation, 'IRR', now(), :kind)"
)
_ENTRY_POSTED_AT = "(SELECT posted_at FROM journal_entries WHERE entry_id = :entry)"
_INSERT_LINE = (
    "INSERT INTO journal_lines (entry_id, posted_at, line_no, account_reference, direction,"
    " amount) VALUES (:entry, " + _ENTRY_POSTED_AT + ", :line_no, :account, :direction, :amount)"
)
_INSERT_CORRECTION = (
    "INSERT INTO journal_entries (entry_id, operation_id, currency, posted_at,"
    " reverses_entry_id, adjusts_entry_id, reason, requested_by)"
    " VALUES (:entry, :operation, 'IRR', now(), :reverses, :adjusts, :reason, :requested_by)"
)
_INSERT_OPERATION = (
    "INSERT INTO posting_operations (operation_id, request_fingerprint, recorded_at,"
    " journal_entry_id, rejection_reason, rejection_detail)"
    " VALUES (:operation, :fingerprint, now(), :entry, :reason, :detail)"
)


def _account(engine, reference: str = str(ALICE), **overrides) -> None:
    params = {"reference": reference, "balance": 1_000, "floor": 0, "status": "ACTIVE"}
    write(engine, _INSERT_ACCOUNT, {**params, **overrides})


def _entry(engine) -> tuple[uuid.UUID, str]:
    """One entry row (no lines yet); the caller adds the lines."""
    entry, operation_id = uuid.uuid4(), str(operation())
    write(engine, _INSERT_ENTRY, {"entry": entry, "operation": operation_id})
    return entry, operation_id


def _line_params(entry: uuid.UUID, line_no: int, **overrides) -> dict:
    params = {
        "entry": entry,
        "line_no": line_no,
        "account": str(ALICE),
        "direction": "DEBIT",
        "amount": 100,
    }
    return {**params, **overrides}


def _balanced_entry(engine) -> uuid.UUID:
    """A committed, balanced entry: Alice -> Bob, 100."""
    _account(engine)
    _account(engine, str(BOB))
    entry, _ = _entry(engine)
    with engine.begin() as connection:
        connection.execute(text(_INSERT_LINE), _line_params(entry, 1))
        connection.execute(
            text(_INSERT_LINE),
            _line_params(entry, 2, account=str(BOB), direction="CREDIT"),
        )
    return entry


class TestCheckConstraints:
    def test_a_line_amount_must_be_positive(self, engine):
        entry, _ = _entry(engine)
        expect_constraint(
            engine, _INSERT_LINE, _line_params(entry, 1, amount=0),
            "CheckViolation", "ck_journal_lines_amount_positive",
        )

    def test_a_line_direction_must_be_debit_or_credit(self, engine):
        entry, _ = _entry(engine)
        expect_constraint(
            engine, _INSERT_LINE, _line_params(entry, 1, direction="HOLD"),
            "CheckViolation", "ck_journal_lines_direction_values",
        )

    def test_a_balance_cannot_fall_below_its_floor(self, engine):
        expect_constraint(
            engine, _INSERT_ACCOUNT,
            {"reference": str(ALICE), "balance": 100, "floor": 200, "status": "ACTIVE"},
            "CheckViolation", "ck_ledger_accounts_balance_above_floor",
        )

    def test_a_floor_cannot_be_negative(self, engine):
        expect_constraint(
            engine, _INSERT_ACCOUNT,
            {"reference": str(ALICE), "balance": 1_000, "floor": -1, "status": "ACTIVE"},
            "CheckViolation", "ck_ledger_accounts_min_balance_non_negative",
        )

    def test_an_account_status_must_be_one_of_the_known_states(self, engine):
        expect_constraint(
            engine, _INSERT_ACCOUNT,
            # SUSPENDED was retired: it could not tell a frozen account from a blocked one.
            {"reference": str(ALICE), "balance": 1_000, "floor": 0, "status": "SUSPENDED"},
            "CheckViolation", "ck_ledger_accounts_status_values",
        )

    def test_an_entry_kind_must_be_one_of_the_known_operations(self, engine):
        expect_constraint(
            engine, _INSERT_ENTRY_OF_A_KIND,
            {"entry": uuid.uuid4(), "operation": str(operation()), "kind": "WITHDRAWAL"},
            "CheckViolation", "ck_journal_entries_kind_values",
        )

    def test_an_operation_is_exactly_one_outcome(self, engine):
        base = {"operation": str(operation()), "fingerprint": "a" * 64}
        expect_constraint(
            engine, _INSERT_OPERATION,
            {**base, "entry": None, "reason": None, "detail": None},
            "CheckViolation", "ck_posting_operations_exactly_one_outcome",
        )
        expect_constraint(
            engine, _INSERT_OPERATION,
            {**base, "entry": uuid.uuid4(), "reason": "INSUFFICIENT_FUNDS", "detail": "x"},
            "CheckViolation", "ck_posting_operations_exactly_one_outcome",
        )

    def test_a_rejection_reason_must_be_one_of_the_published_ones(self, engine):
        expect_constraint(
            engine, _INSERT_OPERATION,
            {
                "operation": str(operation()),
                "fingerprint": "a" * 64,
                "entry": None,
                "reason": "NOT_IN_THE_MOOD",
                "detail": "x",
            },
            "CheckViolation", "ck_posting_operations_rejection_reason_values",
        )


class TestForeignKeys:
    def test_a_line_must_belong_to_an_existing_entry(self, engine):
        _account(engine)
        expect_constraint(
            engine,
            # An explicit time, so it is the entry's existence that is refused
            # (and not a missing value).
            "INSERT INTO journal_lines (entry_id, posted_at, line_no, account_reference,"
            " direction, amount) VALUES (:entry, now(), 1, :account, 'DEBIT', 100)",
            {"entry": uuid.uuid4(), "account": str(ALICE)},
            "ForeignKeyViolation", "fk_journal_lines_journal_entries_entry_id",
        )

    def test_a_line_must_carry_its_entry_own_posting_time(self, engine):
        """The copy on the line feeds the statement index, so it may never
        differ from the entry's own time."""
        _account(engine)
        entry, _ = _entry(engine)
        expect_constraint(
            engine,
            "INSERT INTO journal_lines (entry_id, posted_at, line_no, account_reference,"
            " direction, amount) VALUES (:entry, now() - interval '1 second', 1, :account,"
            " 'DEBIT', 100)",
            {"entry": entry, "account": str(ALICE)},
            "ForeignKeyViolation", "fk_journal_lines_journal_entries_entry_id",
        )

    def test_a_line_may_only_touch_a_provisioned_account(self, engine):
        entry, _ = _entry(engine)
        expect_constraint(
            engine, _INSERT_LINE, _line_params(entry, 1, account="990000000000000000"),
            "ForeignKeyViolation", "fk_journal_lines_ledger_accounts_account_reference",
        )

    def test_a_posted_operation_must_point_at_an_existing_entry(self, engine):
        expect_constraint(
            engine, _INSERT_OPERATION,
            {
                "operation": str(operation()),
                "fingerprint": "a" * 64,
                "entry": uuid.uuid4(),
                "reason": None,
                "detail": None,
            },
            "ForeignKeyViolation", "fk_posting_operations_journal_entries_journal_entry_id",
        )

    def test_an_account_with_history_cannot_be_deleted(self, engine):
        _balanced_entry(engine)
        # PostgreSQL 15+ reports a RESTRICT violation with its own class.
        expect_constraint(
            engine, "DELETE FROM ledger_accounts WHERE reference = :reference",
            {"reference": str(ALICE)},
            "RestrictViolation", "fk_journal_lines_ledger_accounts_account_reference",
        )


class TestUniques:
    def test_there_is_at_most_one_journal_entry_per_operation(self, engine):
        _, operation_id = _entry(engine)
        expect_constraint(
            engine, _INSERT_ENTRY,
            {"entry": uuid.uuid4(), "operation": operation_id},
            "UniqueViolation", "uq_journal_entries_operation_id",
        )

    def test_there_is_at_most_one_operation_record_per_operation_id(self, engine):
        base = {
            "operation": str(operation()),
            "fingerprint": "a" * 64,
            "entry": None,
            "reason": "ACCOUNT_INELIGIBLE",
            "detail": "x",
        }
        write(engine, _INSERT_OPERATION, base)
        expect_constraint(
            engine, _INSERT_OPERATION, base,
            "UniqueViolation", "pk_posting_operations",
        )

    def test_line_positions_are_unique_inside_an_entry(self, engine):
        _account(engine)
        _account(engine, str(BOB))
        entry, _ = _entry(engine)

        # One transaction: the entry is balanced, then a third line reuses
        # position 1 — the unique refuses it before the commit-time guard runs.
        with pytest.raises(IntegrityError) as excinfo:
            with engine.begin() as connection:
                connection.execute(text(_INSERT_LINE), _line_params(entry, 1))
                connection.execute(
                    text(_INSERT_LINE),
                    _line_params(entry, 2, account=str(BOB), direction="CREDIT"),
                )
                connection.execute(
                    text(_INSERT_LINE),
                    _line_params(entry, 1, account=str(BOB), direction="CREDIT"),
                )

        assert excinfo.value.orig.__class__.__name__ == "UniqueViolation"
        assert excinfo.value.orig.diag.constraint_name == "uq_journal_lines_entry_position"
        assert count(engine, "journal_lines") == 0  # the whole transaction rolled back


class TestImmutability:
    @pytest.mark.parametrize(
        ("statement", "table"),
        [
            ("UPDATE journal_entries SET posted_at = now()", "journal_entries"),
            ("DELETE FROM journal_entries", "journal_entries"),
            ("UPDATE journal_lines SET amount = 1", "journal_lines"),
            ("DELETE FROM journal_lines", "journal_lines"),
            ("UPDATE posting_operations SET rejection_detail = 'rewritten'", "posting_operations"),
            ("UPDATE posting_operations SET journal_entry_id = NULL, rejection_reason = 'ACCOUNT_INELIGIBLE'", "posting_operations"),
            ("DELETE FROM posting_operations", "posting_operations"),
            ("UPDATE journal_entries SET reason = 'rewritten'", "journal_entries"),
            ("UPDATE journal_entries SET requested_by = 'someone else'", "journal_entries"),
            ("UPDATE journal_entries SET kind = 'LOAN_REPAYMENT'", "journal_entries"),
        ],
    )
    def test_posted_history_and_outcomes_are_insert_only(self, engine, statement, table):
        _balanced_entry(engine)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO posting_operations (operation_id, request_fingerprint,"
                    " recorded_at, journal_entry_id) VALUES (:operation, :fingerprint, now(),"
                    " (SELECT entry_id FROM journal_entries LIMIT 1))"
                ),
                {"operation": str(operation()), "fingerprint": "a" * 64},
            )
        before = count(engine, table)

        expect_trigger(engine, statement, {}, f"{table} is immutable")

        assert count(engine, table) == before


_JUSTIFIED = "ck_journal_entries_correction_is_justified"
_NOT_ITSELF = "ck_journal_entries_does_not_correct_itself"


def _correction(**overrides) -> dict:
    """Parameters of one entry row; by default a plain posting."""
    params = {
        "entry": uuid.uuid4(),
        "operation": str(operation()),
        "reverses": None,
        "adjusts": None,
        "reason": None,
        "requested_by": None,
    }
    return {**params, **overrides}


class TestCorrections:
    """A reversal or an adjustment is an entry row like any other; these tests
    pin what the DATABASE insists on before it stores one."""

    def test_a_justified_reversal_and_a_justified_adjustment_are_stored(self, engine):
        original, _ = _entry(engine)

        write(engine, _INSERT_CORRECTION, _correction(reverses=original, reason="sent twice", requested_by="ops"))
        write(engine, _INSERT_CORRECTION, _correction(adjusts=original, reason="fee waived", requested_by="ops"))

        assert count(engine, "journal_entries") == 3

    def test_a_plain_posting_carries_no_correction_reason(self, engine):
        expect_constraint(
            engine, _INSERT_CORRECTION,
            _correction(reason="why", requested_by="who"),
            "CheckViolation", _JUSTIFIED,
        )

    def test_an_entry_cannot_both_reverse_and_adjust(self, engine):
        original, _ = _entry(engine)

        expect_constraint(
            engine, _INSERT_CORRECTION,
            _correction(reverses=original, adjusts=original, reason="why", requested_by="who"),
            "CheckViolation", _JUSTIFIED,
        )

    @pytest.mark.parametrize("column", ["reverses", "adjusts"])
    @pytest.mark.parametrize("missing", ["reason", "requested_by"])
    @pytest.mark.parametrize("blank", [None, "", "   "])
    def test_a_correction_must_say_why_and_for_whom(self, engine, column, missing, blank):
        original, _ = _entry(engine)
        justified = {"reason": "why", "requested_by": "who", column: original}
        justified[missing] = blank

        expect_constraint(
            engine, _INSERT_CORRECTION, _correction(**justified), "CheckViolation", _JUSTIFIED
        )

    @pytest.mark.parametrize("column", ["reverses", "adjusts"])
    def test_an_entry_cannot_correct_itself(self, engine, column):
        entry = uuid.uuid4()

        expect_constraint(
            engine, _INSERT_CORRECTION,
            _correction(entry=entry, reason="why", requested_by="who", **{column: entry}),
            "CheckViolation", _NOT_ITSELF,
        )

    def test_an_adjustment_must_correct_an_entry_that_exists(self, engine):
        expect_constraint(
            engine, _INSERT_CORRECTION,
            _correction(adjusts=uuid.uuid4(), reason="why", requested_by="who"),
            "ForeignKeyViolation", "fk_journal_entries_journal_entries_adjusts_entry_id",
        )

    def test_an_entry_is_reversed_at_most_once(self, engine):
        original, _ = _entry(engine)
        justified = {"reason": "sent twice", "requested_by": "ops"}
        write(engine, _INSERT_CORRECTION, _correction(reverses=original, **justified))

        expect_constraint(
            engine, _INSERT_CORRECTION,
            _correction(reverses=original, **justified),
            "UniqueViolation", "uq_journal_entries_reverses_entry_id",
        )

    def test_an_entry_may_be_adjusted_more_than_once(self, engine):
        original, _ = _entry(engine)
        justified = {"reason": "fee waived", "requested_by": "ops"}
        write(engine, _INSERT_CORRECTION, _correction(adjusts=original, **justified))

        write(engine, _INSERT_CORRECTION, _correction(adjusts=original, **justified))

        assert count(engine, "journal_entries") == 3


class TestBalanceGuard:
    def test_an_unbalanced_entry_cannot_be_committed(self, engine):
        _account(engine)
        _account(engine, str(BOB))
        entry, operation_id = uuid.uuid4(), str(operation())

        # The entry row and both lines travel in ONE transaction.
        with pytest.raises(ProgrammingError) as excinfo:
            with engine.begin() as connection:
                connection.execute(
                    text(_INSERT_ENTRY), {"entry": entry, "operation": operation_id}
                )
                connection.execute(text(_INSERT_LINE), _line_params(entry, 1, amount=100))
                connection.execute(
                    text(_INSERT_LINE),
                    _line_params(entry, 2, account=str(BOB), direction="CREDIT", amount=90),
                )

        assert excinfo.value.orig.__class__.__name__ == "RaiseException"
        assert "unbalanced: debits 100, credits 90" in str(excinfo.value.orig)
        # The refused COMMIT takes the whole transaction back with it.
        assert count(engine, "journal_entries") == 0
        assert count(engine, "journal_lines") == 0

    def test_a_lone_line_cannot_be_committed_either(self, engine):
        _account(engine)
        entry, operation_id = uuid.uuid4(), str(operation())

        with pytest.raises(ProgrammingError) as excinfo:
            with engine.begin() as connection:
                connection.execute(
                    text(_INSERT_ENTRY), {"entry": entry, "operation": operation_id}
                )
                connection.execute(text(_INSERT_LINE), _line_params(entry, 1))

        assert "unbalanced" in str(excinfo.value.orig)
        assert count(engine, "journal_entries") == 0

    def test_lines_written_one_by_one_balance_at_commit(self, engine):
        _balanced_entry(engine)

        assert count(engine, "journal_entries") == 1
        assert count(engine, "journal_lines") == 2

    def test_the_guard_lets_another_entry_in_the_same_transaction_pass(self, engine):
        """The guard checks the entry each line belongs to, nothing else."""
        _account(engine)
        _account(engine, str(BOB))
        with engine.begin() as connection:
            for _entry_number in (1, 2):
                entry, operation_id = uuid.uuid4(), str(operation())
                connection.execute(
                    text(_INSERT_ENTRY), {"entry": entry, "operation": operation_id}
                )
                connection.execute(text(_INSERT_LINE), _line_params(entry, 1, amount=10))
                connection.execute(
                    text(_INSERT_LINE),
                    _line_params(entry, 2, account=str(BOB), direction="CREDIT", amount=10),
                )

        assert count(engine, "journal_entries") == 2
        assert count(engine, "journal_lines") == 4


class TestTheSchemaHoldsTheWholeVocabulary:
    """Every value the domain can produce must fit its column.

    The lists are taken from the domain enums themselves, so a new value
    that some column is too narrow for fails here instead of in production
    (a VARCHAR(8) once made "SUSPENDED" unstorable).
    """

    @pytest.mark.parametrize("status", [member.value for member in LedgerAccountStatus])
    def test_every_account_status_can_be_stored(self, engine, status):
        _account(engine, status=status)

        assert count(engine, "ledger_accounts") == 1

    @pytest.mark.parametrize("normal_balance", [member.value for member in Direction])
    def test_every_normal_balance_can_be_stored(self, engine, normal_balance):
        write(
            engine,
            "INSERT INTO ledger_accounts (reference, control_code, normal_balance,"
            " currency, balance, status) VALUES (:reference, '2100', :normal_balance,"
            " 'IRR', 0, 'ACTIVE')",
            {"reference": str(ALICE), "normal_balance": normal_balance},
        )

        assert count(engine, "ledger_accounts") == 1

    @pytest.mark.parametrize("direction", [member.value for member in Direction])
    def test_every_line_direction_can_be_stored(self, engine, direction):
        other = "CREDIT" if direction == "DEBIT" else "DEBIT"
        _account(engine)
        _account(engine, str(BOB))
        with engine.begin() as connection:
            entry, operation_id = uuid.uuid4(), str(operation())
            connection.execute(text(_INSERT_ENTRY), {"entry": entry, "operation": operation_id})
            connection.execute(text(_INSERT_LINE), _line_params(entry, 1, direction=direction))
            connection.execute(
                text(_INSERT_LINE),
                _line_params(entry, 2, account=str(BOB), direction=other),
            )

        assert count(engine, "journal_lines") == 2

    @pytest.mark.parametrize("kind", [member.value for member in PostingKind])
    def test_every_posting_kind_can_be_stored(self, engine, kind):
        write(
            engine, _INSERT_ENTRY_OF_A_KIND,
            {"entry": uuid.uuid4(), "operation": str(operation()), "kind": kind},
        )

        assert count(engine, "journal_entries") == 1

    @pytest.mark.parametrize("failure", [member.value for member in Failure])
    def test_every_dead_letter_reason_can_be_stored(self, engine, failure):
        write(
            engine,
            "INSERT INTO dead_letter_events (event_id, topic, partition, topic_offset,"
            " handler_name, value, failure, reason, attempts) VALUES"
            " (:id, 'account.events.v1', 0, 0, 'ledger.account-lifecycle', '{}', :failure, 'why', 1)",
            {"id": uuid.uuid4(), "failure": failure},
        )

        assert count(engine, "dead_letter_events") == 1

    @pytest.mark.parametrize("reason", [member.value for member in RejectionReason])
    def test_every_rejection_reason_can_be_stored(self, engine, reason):
        write(
            engine, _INSERT_OPERATION,
            {
                "operation": str(operation()),
                "fingerprint": "a" * 64,
                "entry": None,
                "reason": reason,
                "detail": "x",
            },
        )

        assert count(engine, "posting_operations") == 1


def _reservation_schema_facts(engine) -> tuple[int, int, int, int]:
    """What the reservations revision creates, counted: its two tables, the
    account's ``reserved`` column, the foreign keys it made deferrable, and
    its trigger function."""
    with engine.connect() as connection:
        tables = connection.execute(
            text(
                "SELECT count(*) FROM information_schema.tables"
                " WHERE table_schema = 'public' AND table_name IN"
                " ('reservations', 'reservation_status_history')"
            )
        ).scalar_one()
        reserved = connection.execute(
            text(
                "SELECT count(*) FROM information_schema.columns"
                " WHERE table_name = 'ledger_accounts' AND column_name = 'reserved'"
            )
        ).scalar_one()
        deferrable = connection.execute(
            text(
                "SELECT count(*) FROM pg_constraint WHERE contype = 'f' AND condeferrable"
                " AND conname IN ('fk_journal_lines_journal_entries_entry_id',"
                " 'fk_posting_operations_journal_entries_journal_entry_id',"
                " 'fk_reservations_journal_entries_journal_entry_id',"
                " 'fk_reservation_status_history_reservations_reservation_id')"
            )
        ).scalar_one()
        functions = connection.execute(
            text("SELECT count(*) FROM pg_proc WHERE proname = 'reservations_forbid_rewrite'")
        ).scalar_one()
    return int(tables), int(reserved), int(deferrable), int(functions)


class TestModelsMatchTheMigration:
    def test_the_migration_and_the_models_agree(self, engine):
        """Autogenerate must find nothing left to change: model == database."""
        from alembic.autogenerate import compare_metadata
        from alembic.migration import MigrationContext

        with engine.connect() as connection:
            migration_context = MigrationContext.configure(
                connection,
                opts={"compare_type": True, "compare_server_default": True},
            )
            difference = compare_metadata(migration_context, Base.metadata)

        assert difference == []

    def test_the_migration_can_be_undone_and_redone(self, engine):
        """``downgrade`` must really remove everything ``upgrade`` created."""
        from alembic import command

        from tests.integration.conftest import SUITE_DB_URL
        from tests.support.database import PROJECT_ROOT

        alembic_config = Config(str(PROJECT_ROOT / "alembic.ini"))
        alembic_config.attributes["db_url"] = SUITE_DB_URL
        engine.dispose()  # no pooled connection may hold a lock on the tables
        try:
            # One step at a time: each revision's own downgrade must work.
            command.downgrade(alembic_config, "372c96f0cebe")
            assert _reservation_schema_facts(engine) == (0, 0, 0, 0)
            command.upgrade(alembic_config, "head")
            assert _reservation_schema_facts(engine) == (2, 1, 4, 1)

            command.downgrade(alembic_config, "70fc67a01809")
            with engine.connect() as connection:
                columns = connection.execute(
                    text(
                        "SELECT count(*) FROM information_schema.columns"
                        " WHERE table_name = 'journal_lines' AND column_name = 'posted_at'"
                    )
                ).scalar_one()
            assert columns == 0  # the statement index revision is fully undone
            command.upgrade(alembic_config, "head")
            with engine.connect() as connection:
                index = connection.execute(
                    text(
                        "SELECT count(*) FROM pg_indexes"
                        " WHERE indexname = 'ix_journal_lines_statement'"
                    )
                ).scalar_one()
            assert index == 1

            command.downgrade(alembic_config, "base")
            with engine.connect() as connection:
                tables = connection.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables"
                        " WHERE table_schema = 'public' AND table_name IN"
                        " ('ledger_accounts', 'journal_entries', 'journal_lines',"
                        " 'posting_operations', 'reservations',"
                        " 'reservation_status_history', 'outbox_events',"
                        " 'processed_events', 'deferred_account_events',"
                        " 'dead_letter_events')"
                    )
                ).scalars().all()
                functions = connection.execute(
                    text(
                        "SELECT count(*) FROM pg_proc WHERE proname IN"
                        " ('ledger_forbid_rewrite', 'ledger_assert_entry_balanced',"
                        " 'reservations_forbid_rewrite', 'outbox_events_guard',"
                        " 'deferred_account_events_guard', 'dead_letter_events_guard')"
                    )
                ).scalar_one()
            assert tables == []
            assert functions == 0
        finally:
            # Whatever happened above, the rest of the suite needs its schema.
            command.upgrade(alembic_config, "head")
        assert count(engine, "ledger_accounts") == 0
