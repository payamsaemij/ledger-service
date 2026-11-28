"""The account lifecycle against real PostgreSQL.

The domain decides what a status allows; these tests show the decision
survives the database: every status and the moment it was set are stored
and read back, a change older than the last one does not move an account
back, and an account the ledger is closing is closed by the posting that
empties it. A bank account has at most one ledger account, and Account
Service's events find that account by the bank account's id.

Every test starts from a world where Alice holds 1,000.
"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.posting import PostingVerdict
from app.domain.ledger import (
    BANK_ACCOUNT_STATUSES,
    AccountReference,
    Direction,
    LedgerAccount,
    LedgerAccountStatus,
    StaleAccountStatusError,
    default_chart,
)
from tests.integration.conftest import SUITE_DB_URL
from tests.support.database import PROJECT_ROOT, balance
from tests.support.ledger import ALICE, BOB, CASH, line, operation
from tests.support.schema import read_row, write
from tests.support.world import open_world


def _at(second: int) -> datetime:
    """A moment in the life of an account: the seconds after noon, 1 Jan 2026."""
    return datetime(2026, 1, 1, 12, 0, second, tzinfo=UTC)


def _stored(engine, reference=ALICE) -> tuple:
    """(status, status_changed_at, bank_account_id) of one stored account."""
    with engine.connect() as connection:
        return tuple(
            connection.execute(
                text(
                    "SELECT status, status_changed_at, bank_account_id FROM ledger_accounts"
                    " WHERE reference = :reference"
                ),
                {"reference": str(reference)},
            ).one()
        )


def _reported(uow_factory, reference, status, *, moment) -> None:
    """Store what Account Service reported: ``reference`` is ``status`` since ``moment``."""
    with uow_factory() as uow:
        account = uow.accounts.get_locked({reference})[reference]
        uow.accounts.save(account.status_changed(status, changed_at=moment))
        uow.commit()


def _post(uow_factory, *lines) -> PostingVerdict:
    return PostJournalHandler(uow_factory()).handle(PostJournalCommand(operation(), lines)).verdict


def _inbound(amount: int):
    """Money arriving at Alice from the bank's cash."""
    return line(CASH, Direction.DEBIT, amount), line(ALICE, Direction.CREDIT, amount)


class TestWhatTheDatabaseKeeps:
    @pytest.mark.parametrize("status", sorted(BANK_ACCOUNT_STATUSES, key=lambda s: s.value))
    def test_every_reported_status_and_its_moment_are_stored_and_read_back(
        self, uow_factory, engine, status
    ):
        reference, bank_account_id = AccountReference("903019700101123459"), uuid4()
        with uow_factory() as uow:
            # A bank account's ledger account: empty, so every status fits it.
            uow.accounts.add(
                LedgerAccount.provision(reference, default_chart(), bank_account_id=bank_account_id)
            )
            uow.commit()

        _reported(uow_factory, reference, status, moment=_at(5))

        assert _stored(engine, reference) == (status.value, _at(5), bank_account_id)
        with uow_factory() as uow:
            account = uow.accounts.get(reference)
            uow.rollback()
        assert (account.status, account.status_changed_at, account.bank_account_id) == (
            status,
            _at(5),
            bank_account_id,
        )

    def test_a_change_older_than_the_last_one_does_not_move_the_account_back(
        self, uow_factory, engine
    ):
        open_world(uow_factory)
        _reported(uow_factory, ALICE, LedgerAccountStatus.BLOCKED, moment=_at(10))

        with pytest.raises(StaleAccountStatusError):
            _reported(uow_factory, ALICE, LedgerAccountStatus.FROZEN, moment=_at(4))

        assert _stored(engine)[:2] == ("BLOCKED", _at(10))


class TestWhatAStatusAllows:
    def test_a_frozen_account_still_receives_money_but_pays_nothing(self, uow_factory, engine):
        open_world(uow_factory)
        _reported(uow_factory, ALICE, LedgerAccountStatus.FROZEN, moment=_at(1))

        assert _post(uow_factory, *_inbound(500)) is PostingVerdict.POSTED
        assert (
            _post(uow_factory, line(ALICE, Direction.DEBIT, 100), line(BOB, Direction.CREDIT, 100))
            is PostingVerdict.ACCOUNT_INELIGIBLE
        )

        assert (balance(engine, ALICE), balance(engine, BOB)) == (1_500, 0)

    def test_an_account_the_ledger_is_closing_is_closed_by_the_posting_that_empties_it(
        self, uow_factory, engine
    ):
        open_world(uow_factory)
        _reported(uow_factory, ALICE, LedgerAccountStatus.CLOSED, moment=_at(1))
        assert _stored(engine)[:2] == ("CLOSING", _at(1))  # 1,000 is still in it
        with uow_factory() as uow:
            closing = uow.accounts.get(ALICE)
            uow.rollback()
        assert closing.status is LedgerAccountStatus.CLOSING

        paid_out = _post(
            uow_factory,
            line(ALICE, Direction.DEBIT, 1_000),
            line(BOB, Direction.CREDIT, 1_000),
        )

        assert paid_out is PostingVerdict.POSTED
        assert _stored(engine) == ("CLOSED", _at(1), None)  # the close is still Account Service's
        assert balance(engine, BOB) == 1_000
        # Nothing more can come in.
        assert _post(uow_factory, *_inbound(1)) is PostingVerdict.ACCOUNT_INELIGIBLE


class TestTheMigrationOfTheFormerStatuses:
    def test_a_suspended_account_becomes_blocked_when_the_new_statuses_arrive(self, engine):
        """Until the ledger followed Account Service it had one status for
        "takes nothing", SUSPENDED. The migration that introduces the real
        statuses must carry those accounts over, not refuse to run."""
        alembic_config = Config(str(PROJECT_ROOT / "alembic.ini"))
        alembic_config.attributes["db_url"] = SUITE_DB_URL
        engine.dispose()  # no pooled connection may hold a lock on the table
        insert = (
            "INSERT INTO ledger_accounts (reference, control_code, normal_balance, currency,"
            " balance, min_balance, status) VALUES (:reference, '2100', 'CREDIT', 'IRR',"
            " :balance, 0, :status)"
        )
        try:
            command.downgrade(alembic_config, "9857a25bf197")
            write(engine, insert, {"reference": str(ALICE), "balance": 5, "status": "SUSPENDED"})
            write(engine, insert, {"reference": str(BOB), "balance": 0, "status": "ACTIVE"})

            command.upgrade(alembic_config, "head")

            with engine.connect() as connection:
                carried_over = connection.execute(
                    text(
                        "SELECT reference, status, balance, status_changed_at FROM ledger_accounts"
                        " ORDER BY reference"
                    )
                ).all()
        finally:
            # Whatever happened above, the rest of the suite needs its schema.
            command.upgrade(alembic_config, "head")

        assert [tuple(row) for row in carried_over] == [
            (str(ALICE), "BLOCKED", 5, None),  # still taking nothing
            (str(BOB), "ACTIVE", 0, None),
        ]


class TestOneLedgerAccountPerBankAccount:
    def test_a_bank_account_cannot_get_a_second_ledger_account(self, uow_factory):
        bank_account_id = uuid4()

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
        bank_account_id = uuid4()
        reference = AccountReference("903019700101123459")
        with uow_factory() as uow:
            uow.accounts.add(
                LedgerAccount.provision(reference, default_chart(), bank_account_id=bank_account_id)
            )
            uow.commit()

        with uow_factory() as uow:
            found = uow.accounts.reference_of_bank_account(bank_account_id)
            unknown = uow.accounts.reference_of_bank_account(uuid4())
            uow.rollback()

        assert (found, unknown) == (reference, None)

    def test_the_lookup_locks_and_loads_nothing(self, uow_factory):
        """Finding the account is not loading it: a change must load it again, under its lock."""
        bank_account_id = uuid4()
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
        bank_account_id = uuid4()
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

        assert read_row(
            engine, "SELECT status FROM ledger_accounts WHERE reference = :reference", {"reference": str(reference)}
        ) == ("FROZEN",)
