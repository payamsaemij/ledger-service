"""ProvisionOwnAccountsHandler — the ledger's own accounts, opened before the first posting moves them (in-memory ports).

Cash, loans, settlements in transit, fee income and interest income are what
every other account is posted against. Account Service's events open the
accounts behind bank accounts; nothing opens these five but this use case,
which runs when the service starts.
"""

import pytest

from app.application.ledger.commands.post_operation import (
    PostOperationCommand,
    PostOperationHandler,
)
from app.application.ledger.maintenance.provision_own_accounts import (
    ProvisionOwnAccountsHandler,
)
from app.application.ledger.posting import PostingVerdict
from app.domain.ledger import (
    CASH_CONTROL,
    EXTERNAL_RAIL_CONTROL,
    FEE_INCOME_CONTROL,
    INTEREST_INCOME_CONTROL,
    LOANS_CONTROL,
    Currency,
    Direction,
    LedgerAccountStatus,
    LoanDisbursementPosting,
    OperationId,
    TransferPosting,
    own_accounts,
)
from tests.support.ledger import ALICE, BOB, FEE, INTEREST, LOANS, irr
from tests.support.world import provision, unfunded
from tests.unit.application.fakes import InMemoryStore, InMemoryUnitOfWork, World


def _uow(store: InMemoryStore) -> InMemoryUnitOfWork:
    return InMemoryUnitOfWork(store)


def _provision(store: InMemoryStore):
    return ProvisionOwnAccountsHandler(_uow(store)).handle()


def _post(store: InMemoryStore, operation_id: str, posting) -> PostingVerdict:
    return PostOperationHandler(_uow(store)).handle(
        PostOperationCommand(OperationId(operation_id), posting)
    ).verdict


def _a_ledger_with_customers() -> InMemoryStore:
    """Two bank accounts, opened the way Account Service's events open them."""
    store = InMemoryStore()
    provision(lambda: _uow(store), *unfunded(ALICE, BOB))
    return store


class TestAnEmptyLedger:
    def test_it_gets_every_one_of_the_ledgers_own_accounts(self) -> None:
        store = InMemoryStore()

        created = _provision(store)

        assert tuple(account.reference for account in created) == own_accounts()
        assert len(created) == 5
        assert set(store.accounts) == set(own_accounts())

    def test_each_opens_empty_and_ready(self) -> None:
        store = InMemoryStore()

        for account in _provision(store):
            assert account.balance.amount == 0
            assert account.reserved.amount == 0
            assert account.status is LedgerAccountStatus.ACTIVE
            assert account.currency is Currency.IRR
            assert account.bank_account_id is None  # no bank account stands behind it

    @pytest.mark.parametrize(
        ("position", "control", "normal_balance"),
        [
            (0, CASH_CONTROL, Direction.DEBIT),
            (1, LOANS_CONTROL, Direction.DEBIT),
            (2, EXTERNAL_RAIL_CONTROL, Direction.CREDIT),
            (3, FEE_INCOME_CONTROL, Direction.CREDIT),
            (4, INTEREST_INCOME_CONTROL, Direction.CREDIT),
        ],
        ids=["cash", "loans", "settlements in transit", "fee income", "interest income"],
    )
    def test_each_aggregates_into_its_own_control_account(
        self, position: int, control: str, normal_balance: Direction
    ) -> None:
        store = InMemoryStore()

        _provision(store)

        account = store.accounts[own_accounts()[position]]
        assert (account.control_code, account.normal_balance) == (control, normal_balance)


class TestALedgerThatHasThemAlready:
    def test_a_second_run_opens_nothing(self, world: World) -> None:
        before = dict(world.store.accounts)

        assert _provision(world.store) == ()
        assert world.store.accounts == before

    def test_nothing_is_committed_when_nothing_was_missing(self, world: World) -> None:
        """A start that finds everything in place is a start that writes nothing."""
        commits: list[int] = []
        world.store.before_commit = lambda: commits.append(1)

        _provision(world.store)

        assert commits == []

    def test_an_account_that_moved_money_is_left_as_it_is(self, world: World) -> None:
        _post(world.store, "transfer-1:execute", TransferPosting(ALICE, BOB, irr(1_000), irr(25)))
        fee_income = world.store.accounts[FEE]

        created = _provision(world.store)

        assert created == ()
        assert world.store.accounts[FEE] is fee_income  # neither reset nor rewritten
        assert world.store.accounts[FEE].balance == irr(25)


class TestALedgerThatMissesSome:
    def test_exactly_the_missing_ones_are_opened(self, world: World) -> None:
        """A ledger that started before loans and interest income existed."""
        del world.store.accounts[LOANS]
        del world.store.accounts[INTEREST]
        kept = dict(world.store.accounts)

        created = _provision(world.store)

        assert {account.reference for account in created} == {LOANS, INTEREST}
        assert all(account.balance.amount == 0 for account in created)
        assert set(world.store.accounts) == set(kept) | {LOANS, INTEREST}
        assert {reference: world.store.accounts[reference] for reference in kept} == kept


class TestWhyTheyAreOpened:
    def test_the_first_posting_that_moves_one_finds_it_there(self) -> None:
        store = _a_ledger_with_customers()
        _provision(store)

        verdict = _post(store, "loan-1:disburse", LoanDisbursementPosting(BOB, irr(5_000)))

        assert verdict is PostingVerdict.POSTED
        assert store.accounts[BOB].balance == irr(5_000)
        assert store.accounts[LOANS].balance == irr(5_000)

    def test_without_them_the_posting_is_refused_and_stays_refused(self) -> None:
        """A refusal is the final outcome of an operation id. Opening the
        account afterwards does not give that id a second chance: the caller
        retries under a new one."""
        store = _a_ledger_with_customers()

        first = _post(store, "loan-1:disburse", LoanDisbursementPosting(BOB, irr(5_000)))
        _provision(store)
        under_the_same_id = _post(
            store, "loan-1:disburse", LoanDisbursementPosting(BOB, irr(5_000))
        )
        under_a_new_id = _post(store, "loan-1:disburse:retry", LoanDisbursementPosting(BOB, irr(5_000)))

        assert first is PostingVerdict.ACCOUNT_INELIGIBLE
        assert under_the_same_id is PostingVerdict.ACCOUNT_INELIGIBLE
        assert under_a_new_id is PostingVerdict.POSTED
        assert store.accounts[BOB].balance == irr(5_000)
