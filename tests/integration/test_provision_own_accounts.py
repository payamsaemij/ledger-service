"""Opening the ledger's own accounts against real PostgreSQL.

``add_if_absent`` is one statement that decides and inserts, so two units
of work provisioning the same account cannot both create it — and neither
of them fails. These tests pin that under real parallelism, and what the
start-up use case leaves behind: five accounts, each opened once and
never rewritten by a later start.
"""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import text

from app.application.ledger.balances import RebuildBalancesHandler
from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.maintenance.provision_own_accounts import (
    ProvisionOwnAccountsHandler,
)
from app.domain.ledger import (
    CASH_CONTROL,
    CUSTOMER_DEPOSITS_CONTROL,
    EXTERNAL_RAIL_CONTROL,
    FEE_INCOME_CONTROL,
    INTEREST_INCOME_CONTROL,
    LOANS_CONTROL,
    Currency,
    Direction,
    LedgerAccount,
    LedgerAccountStatus,
    Money,
    default_chart,
    own_accounts,
)
from tests.support.database import count
from tests.support.ledger import (
    ALICE,
    BOB,
    CASH,
    FEE,
    INTEREST,
    LOANS,
    RAIL,
    operation,
    transfer_lines,
)
from tests.support.parallel import in_parallel
from tests.support.world import open_world, unfunded

THREADS = 10

#: The columns an account fills when it is stored — the mapper's own list.
_ACCOUNT_COLUMNS = (
    "reference, control_code, normal_balance, currency, balance, reserved, min_balance,"
    " status, bank_account_id, status_changed_at"
)

#: Every column of an account row: to compare a before with an after and
#: leave a rewrite nowhere to hide (the optimistic version and the timestamps
#: are the database's own).
_COLUMNS = (
    "reference, control_code, normal_balance, currency, balance, reserved, min_balance,"
    " status, bank_account_id, status_changed_at, version, created_at, updated_at"
)

#: What a start leaves, row by row: (reference, control account, normal side,
#: currency, balance, status, optimistic version).
_OPENED = [
    ("CASH", CASH_CONTROL, "DEBIT", "IRR", 0, "ACTIVE", 0),
    ("EXTERNAL-SETTLEMENT", EXTERNAL_RAIL_CONTROL, "CREDIT", "IRR", 0, "ACTIVE", 0),
    ("FEE-INCOME", FEE_INCOME_CONTROL, "CREDIT", "IRR", 0, "ACTIVE", 0),
    ("INTEREST-INCOME", INTEREST_INCOME_CONTROL, "CREDIT", "IRR", 0, "ACTIVE", 0),
    ("LOANS", LOANS_CONTROL, "DEBIT", "IRR", 0, "ACTIVE", 0),
]


def _provision(uow_factory) -> tuple:
    return ProvisionOwnAccountsHandler(uow_factory()).handle()


def _rows(engine) -> list[tuple]:
    """Every account row exactly as it is stored, by reference."""
    with engine.connect() as connection:
        return connection.execute(text(f"SELECT {_COLUMNS} FROM ledger_accounts ORDER BY reference")).all()


class TestAddIfAbsent:
    def test_it_creates_the_account_once(self, uow_factory, engine):
        account = unfunded(ALICE)[0]
        with uow_factory() as uow:
            created = uow.accounts.add_if_absent(account)
            uow.commit()
        with uow_factory() as uow:
            created_again = uow.accounts.add_if_absent(account)
            uow.commit()

        assert (created, created_again) == (True, False)
        assert count(engine, "ledger_accounts") == 1

    def test_it_stores_the_row_exactly_as_the_orm_would(self, uow_factory, engine):
        """The two ways of storing an account write the same thing."""
        by_statement, by_orm = unfunded(ALICE, BOB)
        with uow_factory() as uow:
            uow.accounts.add_if_absent(by_statement)
            uow.accounts.add(by_orm)
            uow.commit()

        with engine.connect() as connection:
            rows = {
                row[0]: row[1:]
                for row in connection.execute(
                    text(f"SELECT {_ACCOUNT_COLUMNS} FROM ledger_accounts")
                )
            }

        assert rows[str(ALICE)] == rows[str(BOB)]

    def test_an_account_that_is_there_already_is_not_rewritten(self, uow_factory, engine):
        """With a balance the new arrival knows nothing of: 25 must survive it."""
        open_world(uow_factory)
        PostJournalHandler(uow_factory()).handle(PostJournalCommand(operation(), transfer_lines()))
        before = _rows(engine)

        with uow_factory() as uow:
            created = uow.accounts.add_if_absent(unfunded(FEE)[0])  # claims a balance of zero
            uow.commit()

        assert created is False
        assert _rows(engine) == before
        assert RebuildBalancesHandler(uow_factory()).discrepancies() == ()

    def test_it_stores_the_account_exactly_as_it_is(self, uow_factory):
        """Not only what one of the own accounts is: a bank account's status,
        the bank account behind it, a floor, and money it already holds."""
        opened_at_account_service = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        account = LedgerAccount(
            reference=ALICE,
            control_code=CUSTOMER_DEPOSITS_CONTROL,
            normal_balance=Direction.CREDIT,
            currency=Currency.IRR,
            balance=Money(500, Currency.IRR),
            reserved=Money(200, Currency.IRR),
            min_balance=Money(100, Currency.IRR),
            status=LedgerAccountStatus.PENDING_ACTIVATION,
            bank_account_id=uuid4(),
            status_changed_at=opened_at_account_service,
        )
        with uow_factory() as uow:
            created = uow.accounts.add_if_absent(account)
            uow.commit()
            found = uow.accounts.get(ALICE)
            uow.rollback()

        assert created is True
        assert found == account

    def test_a_provision_that_is_rolled_back_leaves_nothing(self, uow_factory, engine):
        with uow_factory() as uow:
            uow.accounts.add_if_absent(unfunded(ALICE)[0])
            uow.rollback()

        assert count(engine, "ledger_accounts") == 0

    def test_many_units_of_work_provisioning_one_account_create_it_once(self, uow_factory, engine):
        def provision() -> bool:
            with uow_factory() as uow:
                created = uow.accounts.add_if_absent(unfunded(ALICE)[0])
                uow.commit()
                return created

        created = in_parallel([provision for _ in range(THREADS)])

        assert all(isinstance(answer, bool) for answer in created)  # nobody failed
        assert created.count(True) == 1
        assert count(engine, "ledger_accounts") == 1


class TestProvisioningAtAStart:
    def test_an_empty_database_gets_the_five_own_accounts(self, uow_factory, engine):
        created = _provision(uow_factory)

        assert tuple(account.reference for account in created) == own_accounts()
        kept = (0, 1, 2, 3, 4, 7, 10)  # of the columns of ``_COLUMNS``
        assert [tuple(row[column] for column in kept) for row in _rows(engine)] == _OPENED

    def test_a_second_start_opens_nothing_and_rewrites_nothing(self, uow_factory, engine):
        _provision(uow_factory)
        before = _rows(engine)

        assert _provision(uow_factory) == ()

        assert _rows(engine) == before

    def test_a_start_after_a_posting_leaves_the_moved_account_alone(self, uow_factory, engine):
        _provision(uow_factory)
        PostJournalHandler(uow_factory()).handle(PostJournalCommand(operation(), transfer_lines()))
        before = _rows(engine)

        assert _provision(uow_factory) == ()

        assert _rows(engine) == before

    def test_only_the_missing_ones_are_opened(self, uow_factory, engine):
        """A ledger that started before loans and interest income existed."""
        with uow_factory() as uow:
            for reference in (CASH, RAIL, FEE):
                uow.accounts.add_if_absent(LedgerAccount.provision(reference, default_chart()))
            uow.commit()

        created = _provision(uow_factory)

        assert {account.reference for account in created} == {LOANS, INTEREST}
        assert count(engine, "ledger_accounts") == 5

    def test_many_services_starting_at_once_open_five_accounts(self, uow_factory, engine):
        """Each account is opened exactly once, by whichever start gets there first."""
        created = in_parallel([lambda: _provision(uow_factory) for _ in range(THREADS)])

        assert all(isinstance(accounts, tuple) for accounts in created)  # nobody failed
        opened = sorted(str(account.reference) for accounts in created for account in accounts)
        assert opened == sorted(str(reference) for reference in own_accounts())
        assert count(engine, "ledger_accounts") == 5
