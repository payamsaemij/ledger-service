"""LedgerAccount aggregate rules — provisioning, guarded moves, lifecycle."""

from dataclasses import replace
from uuid import UUID, uuid4

import pytest

from app.domain.ledger import (
    CASH_CONTROL,
    CUSTOMER_DEPOSITS_CONTROL,
    EXTERNAL_RAIL_CONTROL,
    FEE_INCOME_CONTROL,
    AccountError,
    AccountReference,
    Currency,
    Direction,
    FloorBreachError,
    InactiveAccountError,
    InvalidAccountTransitionError,
    JournalLine,
    LedgerAccount,
    LedgerAccountStatus,
    Money,
    NonZeroBalanceCloseError,
    default_chart,
)

ALICE = AccountReference("901019700101123456")
RAIL = AccountReference.external_settlement()
CASH = AccountReference.cash()


def _irr(amount: int) -> Money:
    return Money(amount, Currency.IRR)


def _line(account: AccountReference, direction: Direction, amount: int) -> JournalLine:
    return JournalLine(account, direction, _irr(amount))


def _provision(
    reference: AccountReference = ALICE,
    *,
    floor: int = 0,
    bank_account_id: UUID | None = None,
) -> LedgerAccount:
    return LedgerAccount.provision(
        reference,
        default_chart(),
        min_balance=_irr(floor),
        bank_account_id=bank_account_id,
    )


def _funded(amount: int, reference: AccountReference = ALICE) -> LedgerAccount:
    """An account whose money arrived the only way money can: through a
    journal line on the account's normal side."""
    account = _provision(reference)
    if amount == 0:
        return account
    return account.apply_lines((_line(reference, account.normal_balance, amount),))


def _with_floor(account: LedgerAccount, floor: int) -> LedgerAccount:
    """The same account under a higher floor (a floor cannot be raised after
    birth, so tests build this state directly)."""
    return replace(account, min_balance=_irr(floor))


# --- provisioning ------------------------------------------------------------


def test_an_account_opens_at_zero_and_inherits_from_the_chart() -> None:
    bank_account_id = uuid4()
    alice = _provision(bank_account_id=bank_account_id)

    assert alice.status is LedgerAccountStatus.ACTIVE
    assert alice.balance == _irr(0)
    assert alice.control_code == CUSTOMER_DEPOSITS_CONTROL
    assert alice.normal_balance is Direction.CREDIT  # deposits are owed to customers
    assert alice.bank_account_id == bank_account_id
    assert alice.available_balance == _irr(0)


def test_the_ledger_own_accounts_map_to_their_controls() -> None:
    chart = default_chart()
    rail = LedgerAccount.provision(RAIL, chart)
    fee = LedgerAccount.provision(AccountReference.fee_income(), chart)
    cash = LedgerAccount.provision(CASH, chart)

    assert (rail.control_code, rail.normal_balance) == (EXTERNAL_RAIL_CONTROL, Direction.CREDIT)
    assert (fee.control_code, fee.normal_balance) == (FEE_INCOME_CONTROL, Direction.CREDIT)
    # The bank's own cash is an asset: it grows by debit.
    assert (cash.control_code, cash.normal_balance) == (CASH_CONTROL, Direction.DEBIT)


def test_an_account_cannot_open_below_its_floor() -> None:
    # Every account opens at zero, so a positive floor can never be met at birth.
    with pytest.raises(FloorBreachError):
        _provision(floor=200)


# --- balance movements -------------------------------------------------------


def test_a_line_on_the_normal_side_raises_the_balance_and_the_other_lowers_it() -> None:
    alice = _funded(1_000)
    assert alice.apply_lines((_line(ALICE, Direction.CREDIT, 400),)).balance == _irr(1_400)
    assert alice.apply_lines((_line(ALICE, Direction.DEBIT, 400),)).balance == _irr(600)

    cash = _funded(1_000, CASH)
    assert cash.apply_lines((_line(CASH, Direction.DEBIT, 400),)).balance == _irr(1_400)
    assert cash.apply_lines((_line(CASH, Direction.CREDIT, 400),)).balance == _irr(600)


def test_a_deposit_and_a_withdrawal_move_cash_the_other_way() -> None:
    """A deposit credits the customer and debits the bank's cash; a
    withdrawal reverses both sides."""
    alice, cash = _provision(), _provision(CASH)

    # Each account applies its own line of the entry (apply_entry groups them).
    alice, cash = (
        alice.apply_lines((_line(ALICE, Direction.CREDIT, 500),)),
        cash.apply_lines((_line(CASH, Direction.DEBIT, 500),)),
    )
    assert (alice.balance, cash.balance) == (_irr(500), _irr(500))

    alice, cash = (
        alice.apply_lines((_line(ALICE, Direction.DEBIT, 200),)),
        cash.apply_lines((_line(CASH, Direction.CREDIT, 200),)),
    )
    assert (alice.balance, cash.balance) == (_irr(300), _irr(300))


def test_apply_lines_returns_a_new_instance() -> None:
    account = _funded(1_000)
    richer = account.apply_lines((_line(ALICE, Direction.CREDIT, 400),))
    assert richer.balance == _irr(1_400)
    assert account.balance == _irr(1_000)  # the original is untouched


def test_a_decrease_below_the_floor_is_rejected() -> None:
    account = _with_floor(_funded(1_000), 200)
    with pytest.raises(FloorBreachError) as exc_info:
        account.apply_lines((_line(ALICE, Direction.DEBIT, 900),))
    assert exc_info.value.resulting_balance == 100
    assert exc_info.value.floor == 200
    assert account.balance == _irr(1_000)  # refused means untouched


def test_lines_on_one_account_are_netted() -> None:
    # Balance 5: a debit of 8 alone would breach the floor, but inside one
    # entry only the net movement (+2) matters.
    account = _funded(5)
    moved = account.apply_lines(
        (_line(ALICE, Direction.DEBIT, 8), _line(ALICE, Direction.CREDIT, 10))
    )
    assert moved.balance == _irr(7)


def test_lines_of_another_account_are_rejected() -> None:
    bob = AccountReference("902019850522678907")
    with pytest.raises(AccountError, match="belongs to account"):
        _provision().apply_lines((_line(bob, Direction.CREDIT, 1),))


# --- reprojection (rebuild from the journal only) ----------------------------


def test_reproject_sets_the_balance_the_journal_adds_up_to() -> None:
    rebuilt = _funded(1_000).reproject(_irr(700))
    assert rebuilt.balance == _irr(700)


def test_reproject_refuses_a_balance_below_the_floor() -> None:
    account = _with_floor(_funded(1_000), 800)
    with pytest.raises(FloorBreachError):
        account.reproject(_irr(700))
    assert account.balance == _irr(1_000)


# --- lifecycle ---------------------------------------------------------------


def test_suspended_accounts_reject_lines_and_can_reactivate() -> None:
    suspended = _funded(1_000).suspend()
    assert suspended.status is LedgerAccountStatus.SUSPENDED
    with pytest.raises(InactiveAccountError, match="SUSPENDED"):
        suspended.apply_lines((_line(ALICE, Direction.DEBIT, 1),))
    assert suspended.reactivate().status is LedgerAccountStatus.ACTIVE


def test_close_requires_zero_balance() -> None:
    with pytest.raises(NonZeroBalanceCloseError):
        _funded(5).close()
    drained = _funded(5).apply_lines((_line(ALICE, Direction.DEBIT, 5),))
    assert drained.close().status is LedgerAccountStatus.CLOSED


def test_closed_is_terminal() -> None:
    closed = _provision().close()
    with pytest.raises(InvalidAccountTransitionError):
        closed.reactivate()
    with pytest.raises(InactiveAccountError, match="CLOSED"):
        closed.apply_lines((_line(ALICE, Direction.CREDIT, 1),))
