"""LedgerAccount aggregate rules — provisioning, guarded moves, lifecycle."""

from uuid import uuid4

import pytest

from app.domain.ledger import (
    CUSTOMER_DEPOSITS_CONTROL,
    AccountReference,
    Currency,
    FloorBreachError,
    InactiveAccountError,
    InvalidAccountTransitionError,
    LedgerAccount,
    LedgerAccountStatus,
    Money,
    NonZeroBalanceCloseError,
)


def _open(balance: int = 1_000_000, floor: int = 0) -> LedgerAccount:
    return LedgerAccount.open(
        AccountReference("901019700101123456"),
        CUSTOMER_DEPOSITS_CONTROL,
        Money(balance, Currency.IRR),
        min_balance=Money(floor, Currency.IRR),
        bank_account_id=uuid4(),
    )


def test_open_provisions_active_with_control_link() -> None:
    account = _open()
    assert account.status is LedgerAccountStatus.ACTIVE
    assert account.control_code == CUSTOMER_DEPOSITS_CONTROL
    assert account.bank_account_id is not None
    assert account.available_balance == Money(1_000_000, Currency.IRR)


def test_debit_and_credit_return_new_instances() -> None:
    account = _open(balance=1_000)
    poorer = account.debit(Money(400, Currency.IRR))
    assert poorer.balance == Money(600, Currency.IRR)
    assert account.balance == Money(1_000, Currency.IRR)  # original untouched


def test_debit_respects_the_floor() -> None:
    account = _open(balance=1_000, floor=200)
    with pytest.raises(FloorBreachError) as exc_info:
        account.debit(Money(900, Currency.IRR))
    assert exc_info.value.resulting_balance == 100
    assert exc_info.value.floor == 200


def test_opening_below_floor_is_rejected() -> None:
    with pytest.raises(FloorBreachError):
        _open(balance=100, floor=200)


def test_suspended_accounts_reject_postings_and_reactivate() -> None:
    suspended = _open().suspend()
    assert suspended.status is LedgerAccountStatus.SUSPENDED
    with pytest.raises(InactiveAccountError, match="SUSPENDED"):
        suspended.debit(Money(1, Currency.IRR))
    reactivated = suspended.reactivate()
    assert reactivated.status is LedgerAccountStatus.ACTIVE


def test_close_requires_zero_balance() -> None:
    with pytest.raises(NonZeroBalanceCloseError):
        _open(balance=5).close()
    drained = _open(balance=5).debit(Money(5, Currency.IRR))
    closed = drained.close()
    assert closed.status is LedgerAccountStatus.CLOSED


def test_closed_is_terminal() -> None:
    closed = _open(balance=0).close()
    with pytest.raises(InvalidAccountTransitionError):
        closed.reactivate()
    with pytest.raises(InactiveAccountError):
        closed.credit(Money(1, Currency.IRR))
