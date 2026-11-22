"""LedgerAccount aggregate rules — provisioning, guarded moves, lifecycle."""

from uuid import uuid4

import pytest

from app.domain.ledger import (
    CUSTOMER_DEPOSITS_CONTROL,
    EXTERNAL_RAIL_CONTROL,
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


def _irr(amount: int) -> Money:
    return Money(amount, Currency.IRR)


def _line(account: AccountReference, direction: Direction, amount: int) -> JournalLine:
    return JournalLine(account, direction, _irr(amount))


def _provision(balance: int = 1_000_000, floor: int = 0) -> LedgerAccount:
    return LedgerAccount.provision(
        ALICE,
        default_chart(),
        _irr(balance),
        min_balance=_irr(floor),
        bank_account_id=uuid4(),
    )


def test_provision_inherits_control_and_normal_balance_from_the_chart() -> None:
    alice = _provision()
    assert alice.status is LedgerAccountStatus.ACTIVE
    assert alice.control_code == CUSTOMER_DEPOSITS_CONTROL
    assert alice.normal_balance is Direction.CREDIT  # deposits are owed to customers
    assert alice.bank_account_id is not None
    assert alice.available_balance == _irr(1_000_000)

    rail = LedgerAccount.provision(RAIL, default_chart(), _irr(0))
    assert rail.control_code == EXTERNAL_RAIL_CONTROL
    assert rail.normal_balance is Direction.CREDIT  # owed to the rail until settled


def test_apply_lines_returns_a_new_instance() -> None:
    account = _provision(balance=1_000)
    richer = account.apply_lines((_line(ALICE, Direction.CREDIT, 400),))
    assert richer.balance == _irr(1_400)
    assert account.balance == _irr(1_000)  # the original is untouched


def test_a_decrease_below_the_floor_is_rejected() -> None:
    account = _provision(balance=1_000, floor=200)
    with pytest.raises(FloorBreachError) as exc_info:
        account.apply_lines((_line(ALICE, Direction.DEBIT, 900),))
    assert exc_info.value.resulting_balance == 100
    assert exc_info.value.floor == 200
    assert account.balance == _irr(1_000)  # refused means untouched


def test_lines_on_one_account_are_netted() -> None:
    # Balance 5: a debit of 8 alone would breach the floor, but inside one
    # entry only the net movement (+2) matters.
    account = _provision(balance=5)
    moved = account.apply_lines(
        (_line(ALICE, Direction.DEBIT, 8), _line(ALICE, Direction.CREDIT, 10))
    )
    assert moved.balance == _irr(7)


def test_opening_below_floor_is_rejected() -> None:
    with pytest.raises(FloorBreachError):
        _provision(balance=100, floor=200)


def test_suspended_accounts_reject_lines_and_can_reactivate() -> None:
    suspended = _provision().suspend()
    assert suspended.status is LedgerAccountStatus.SUSPENDED
    with pytest.raises(InactiveAccountError, match="SUSPENDED"):
        suspended.apply_lines((_line(ALICE, Direction.DEBIT, 1),))
    assert suspended.reactivate().status is LedgerAccountStatus.ACTIVE


def test_close_requires_zero_balance() -> None:
    with pytest.raises(NonZeroBalanceCloseError):
        _provision(balance=5).close()
    drained = _provision(balance=5).apply_lines((_line(ALICE, Direction.DEBIT, 5),))
    assert drained.close().status is LedgerAccountStatus.CLOSED


def test_closed_is_terminal() -> None:
    closed = _provision(balance=0).close()
    with pytest.raises(InvalidAccountTransitionError):
        closed.reactivate()
    with pytest.raises(InactiveAccountError, match="CLOSED"):
        closed.apply_lines((_line(ALICE, Direction.CREDIT, 1),))


def test_lines_of_another_account_are_rejected() -> None:
    bob = AccountReference("902019850522678907")
    with pytest.raises(AccountError, match="belongs to account"):
        _provision().apply_lines((_line(bob, Direction.CREDIT, 1),))
