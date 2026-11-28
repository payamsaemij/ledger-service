"""LedgerAccount aggregate rules — provisioning, guarded moves, lifecycle."""

from dataclasses import replace
from datetime import UTC, datetime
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
    InsufficientAvailableBalanceError,
    InvalidAccountTransitionError,
    JournalLine,
    LedgerAccount,
    LedgerAccountStatus,
    Money,
    StaleAccountStatusError,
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
    status: LedgerAccountStatus = LedgerAccountStatus.ACTIVE,
    status_changed_at: datetime | None = None,
) -> LedgerAccount:
    return LedgerAccount.provision(
        reference,
        default_chart(),
        min_balance=_irr(floor),
        bank_account_id=bank_account_id,
        status=status,
        status_changed_at=status_changed_at,
    )


def _opened_at(second: int) -> datetime:
    """A moment in the life of an account: the seconds after noon, 1 Jan 2026."""
    return datetime(2026, 1, 1, 12, 0, second, tzinfo=UTC)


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


# --- reprojection (rebuild from the journal and the reservations) -------------


def test_reproject_sets_the_balance_the_journal_adds_up_to() -> None:
    rebuilt = _funded(1_000).reproject(_irr(700))
    assert rebuilt.balance == _irr(700)


def test_reproject_restores_the_reserved_amount_as_well() -> None:
    account = _funded(1_000).reserve(_irr(300))

    rebuilt = account.reproject(_irr(1_000), _irr(100))  # only 100 is really held
    assert (rebuilt.reserved, rebuilt.available_balance) == (_irr(100), _irr(900))

    # Without a reserved amount, only the balance is rebuilt.
    assert account.reproject(_irr(2_000)).reserved == _irr(300)


def test_reproject_refuses_to_reserve_more_than_the_available_floor_allows() -> None:
    with pytest.raises(FloorBreachError):
        _funded(1_000).reproject(_irr(1_000), _irr(1_001))


# --- holds -------------------------------------------------------------------


def test_an_account_opens_with_nothing_reserved() -> None:
    account = _funded(1_000)

    assert account.reserved == _irr(0)
    assert account.available_balance == _irr(1_000)


def test_a_hold_reserves_funds_without_moving_the_balance() -> None:
    account = _funded(1_000)

    held = account.reserve(_irr(300))

    assert held.balance == _irr(1_000)  # the ledger balance is untouched
    assert held.reserved == _irr(300)
    assert held.available_balance == _irr(700)
    assert account.reserved == _irr(0)  # the original is untouched


def test_holds_accumulate_up_to_the_whole_available_balance() -> None:
    account = _funded(1_000).reserve(_irr(300)).reserve(_irr(700))

    assert (account.reserved, account.available_balance) == (_irr(1_000), _irr(0))


def test_a_hold_larger_than_what_is_available_is_refused() -> None:
    account = _funded(1_000).reserve(_irr(800))

    with pytest.raises(InsufficientAvailableBalanceError) as exc_info:
        account.reserve(_irr(300))

    assert (exc_info.value.available, exc_info.value.requested, exc_info.value.floor) == (
        200,
        300,
        0,
    )
    assert account.reserved == _irr(800)  # refused means untouched


def test_a_hold_may_not_take_the_floor_either() -> None:
    account = _with_floor(_funded(1_000), 500)

    with pytest.raises(InsufficientAvailableBalanceError) as exc_info:
        account.reserve(_irr(501)
    )
    assert exc_info.value.floor == 500
    assert account.reserve(_irr(500)).available_balance == _irr(500)


def test_a_hold_must_be_positive() -> None:
    with pytest.raises(AccountError, match="positive amount"):
        _funded(1_000).reserve(_irr(0))


def test_a_blocked_account_takes_no_new_holds() -> None:
    blocked = _funded(1_000).status_changed(LedgerAccountStatus.BLOCKED, changed_at=_opened_at(1))

    with pytest.raises(InactiveAccountError, match="BLOCKED"):
        blocked.reserve(_irr(100))


def test_releasing_gives_the_funds_back() -> None:
    account = _funded(1_000).reserve(_irr(300))

    released = account.unreserve(_irr(300))

    assert (released.reserved, released.available_balance) == (_irr(0), _irr(1_000))


def test_more_than_what_is_held_cannot_be_released() -> None:
    with pytest.raises(AccountError, match="cannot be released"):
        _funded(1_000).reserve(_irr(300)).unreserve(_irr(301))


def test_held_money_cannot_be_spent_by_a_posting() -> None:
    account = _funded(1_000).reserve(_irr(800))

    with pytest.raises(FloorBreachError) as exc_info:
        account.apply_lines((_line(ALICE, Direction.DEBIT, 300),))

    assert exc_info.value.resulting_balance == -100  # 1,000 - 300 - 800
    assert account.balance == _irr(1_000)  # refused means untouched
    # Everything that IS available can still be spent.
    assert account.apply_lines((_line(ALICE, Direction.DEBIT, 200),)).available_balance == _irr(0)


def test_the_floor_is_checked_against_what_would_be_left_available() -> None:
    account = _with_floor(_funded(1_000), 100).reserve(_irr(800))

    with pytest.raises(FloorBreachError) as exc_info:
        account.apply_lines((_line(ALICE, Direction.DEBIT, 150),))

    assert (exc_info.value.resulting_balance, exc_info.value.floor) == (50, 100)


def test_credits_are_never_blocked_by_holds() -> None:
    account = _funded(1_000).reserve(_irr(1_000))

    richer = account.apply_lines((_line(ALICE, Direction.CREDIT, 500),))

    assert (richer.balance, richer.reserved, richer.available_balance) == (
        _irr(1_500),
        _irr(1_000),
        _irr(500),
    )


def test_a_debit_normal_account_reserves_its_balance_the_same_way() -> None:
    cash = _funded(1_000, CASH).reserve(_irr(400))

    assert cash.available_balance == _irr(600)
    with pytest.raises(FloorBreachError):  # a credit lowers a debit-normal account
        cash.apply_lines((_line(CASH, Direction.CREDIT, 700),))


def test_an_account_cannot_be_in_an_impossible_held_state() -> None:
    with pytest.raises(AccountError, match="more than its balance"):
        replace(_funded(1_000), reserved=_irr(1_001))
    with pytest.raises(ValueError, match="non-negative"):  # Money forbids it outright
        _irr(-1)
    with pytest.raises(FloorBreachError):  # below the floor once holds are counted
        replace(_with_floor(_funded(1_000), 100), reserved=_irr(950))


def test_reproject_refuses_a_balance_below_the_floor() -> None:
    account = _with_floor(_funded(1_000), 800)
    with pytest.raises(FloorBreachError):
        account.reproject(_irr(700))
    assert account.balance == _irr(1_000)


# --- lifecycle (Account Service's events drive it) ---------------------------


def test_a_bank_account_is_born_pending_activation() -> None:
    account = _provision(
        bank_account_id=uuid4(),
        status=LedgerAccountStatus.PENDING_ACTIVATION,
        status_changed_at=_opened_at(0),
    )

    assert (account.status, account.status_changed_at) == (
        LedgerAccountStatus.PENDING_ACTIVATION,
        _opened_at(0),
    )
    with pytest.raises(InactiveAccountError, match="PENDING_ACTIVATION"):
        account.apply_lines((_line(ALICE, Direction.CREDIT, 1),))


@pytest.mark.parametrize(
    "status",
    [
        LedgerAccountStatus.FROZEN,
        LedgerAccountStatus.BLOCKED,
        LedgerAccountStatus.CLOSED,
        LedgerAccountStatus.CLOSING,
    ],
)
def test_an_account_can_only_be_born_pending_or_active(status: LedgerAccountStatus) -> None:
    with pytest.raises(AccountError, match="cannot open as"):
        _provision(status=status, status_changed_at=_opened_at(0))


def test_the_status_follows_account_service() -> None:
    account = _provision(
        status=LedgerAccountStatus.PENDING_ACTIVATION, status_changed_at=_opened_at(0)
    )

    active = account.status_changed(LedgerAccountStatus.ACTIVE, changed_at=_opened_at(1))
    frozen = active.status_changed(LedgerAccountStatus.FROZEN, changed_at=_opened_at(2))
    blocked = frozen.status_changed(LedgerAccountStatus.BLOCKED, changed_at=_opened_at(3))

    assert [step.status for step in (active, frozen, blocked)] == [
        LedgerAccountStatus.ACTIVE,
        LedgerAccountStatus.FROZEN,
        LedgerAccountStatus.BLOCKED,
    ]
    assert blocked.status_changed_at == _opened_at(3)
    assert blocked.status_changed(LedgerAccountStatus.ACTIVE, changed_at=_opened_at(4)).balance == _irr(0)


def test_a_change_older_than_the_last_one_is_stale() -> None:
    """An event redelivered out of order must not move the account back."""
    account = _provision(status=LedgerAccountStatus.PENDING_ACTIVATION, status_changed_at=_opened_at(0))
    current = account.status_changed(LedgerAccountStatus.ACTIVE, changed_at=_opened_at(10))

    with pytest.raises(StaleAccountStatusError) as exc_info:
        current.status_changed(LedgerAccountStatus.FROZEN, changed_at=_opened_at(5))

    assert (exc_info.value.status, exc_info.value.reported) == ("ACTIVE", "FROZEN")
    assert (current.status, current.status_changed_at) == (LedgerAccountStatus.ACTIVE, _opened_at(10))


def test_a_change_after_a_gap_is_applied_as_it_stands() -> None:
    """A freeze in between was never delivered: Account Service's latest word wins."""
    account = _provision(status=LedgerAccountStatus.PENDING_ACTIVATION, status_changed_at=_opened_at(0))
    active = account.status_changed(LedgerAccountStatus.ACTIVE, changed_at=_opened_at(1))

    blocked = active.status_changed(LedgerAccountStatus.BLOCKED, changed_at=_opened_at(11))

    assert blocked.status is LedgerAccountStatus.BLOCKED


def test_a_frozen_account_still_takes_money_in_but_pays_nothing_out() -> None:
    frozen = _funded(1_000).status_changed(LedgerAccountStatus.FROZEN, changed_at=_opened_at(1))

    richer = frozen.apply_lines((_line(ALICE, Direction.CREDIT, 500),))

    assert (richer.balance, richer.status) == (_irr(1_500), LedgerAccountStatus.FROZEN)
    with pytest.raises(InactiveAccountError, match="FROZEN"):
        frozen.apply_lines((_line(ALICE, Direction.DEBIT, 1),))
    with pytest.raises(InactiveAccountError, match="FROZEN"):
        frozen.reserve(_irr(100))


def test_what_a_frozen_account_takes_follows_its_normal_side() -> None:
    """Cash is debit-normal: a debit raises it, a credit lowers it."""
    frozen = _funded(1_000, CASH).status_changed(LedgerAccountStatus.FROZEN, changed_at=_opened_at(1))

    richer = frozen.apply_lines((_line(CASH, Direction.DEBIT, 100),))

    assert richer.balance == _irr(1_100)
    with pytest.raises(InactiveAccountError, match="FROZEN"):
        frozen.apply_lines((_line(CASH, Direction.CREDIT, 100),))


def test_a_blocked_account_takes_nothing_until_it_is_unblocked() -> None:
    blocked = _funded(1_000).status_changed(LedgerAccountStatus.BLOCKED, changed_at=_opened_at(1))

    with pytest.raises(InactiveAccountError, match="BLOCKED"):
        blocked.apply_lines((_line(ALICE, Direction.CREDIT, 1),))
    with pytest.raises(InactiveAccountError, match="BLOCKED"):
        blocked.apply_lines((_line(ALICE, Direction.DEBIT, 1),))
    with pytest.raises(InactiveAccountError, match="BLOCKED"):
        blocked.apply_lines((_line(ALICE, Direction.CREDIT, 1), _line(ALICE, Direction.DEBIT, 1),))

    unblocked = blocked.status_changed(LedgerAccountStatus.ACTIVE, changed_at=_opened_at(2))
    assert unblocked.balance == _irr(1_000)  # exactly where it was


def test_an_account_closes_only_with_nothing_left_in_it() -> None:
    closed = _provision().status_changed(LedgerAccountStatus.CLOSED, changed_at=_opened_at(1))

    assert (closed.status, closed.status_changed_at) == (LedgerAccountStatus.CLOSED, _opened_at(1))
    with pytest.raises(InactiveAccountError, match="CLOSED"):
        closed.apply_lines((_line(ALICE, Direction.CREDIT, 1),))


def test_closing_a_funded_account_leaves_the_money_able_to_leave() -> None:
    """Account Service closed the bank account while 1,000 was still here."""
    closing = _funded(1_000).status_changed(LedgerAccountStatus.CLOSED, changed_at=_opened_at(1))
    assert closing.status is LedgerAccountStatus.CLOSING

    with pytest.raises(InactiveAccountError, match="CLOSING"):
        closing.apply_lines((_line(ALICE, Direction.CREDIT, 1),))

    emptier = closing.apply_lines((_line(ALICE, Direction.DEBIT, 600),))
    assert (emptier.balance, emptier.status) == (_irr(400), LedgerAccountStatus.CLOSING)

    closed = emptier.apply_lines((_line(ALICE, Direction.DEBIT, 400),))
    assert (closed.balance, closed.status) == (_irr(0), LedgerAccountStatus.CLOSED)
    assert closed.status_changed_at == _opened_at(1)  # the close is still Account Service's


def test_a_rebuild_that_finds_nothing_left_closes_a_closing_account() -> None:
    closing = _funded(1_000).status_changed(LedgerAccountStatus.CLOSED, changed_at=_opened_at(1))

    assert closing.reproject(_irr(0)).status is LedgerAccountStatus.CLOSED


@pytest.mark.parametrize("funded", [True, False], ids=["still funded", "already empty"])
def test_nothing_reopens_what_account_service_has_closed(funded: bool) -> None:
    final = _funded(1_000) if funded else _provision()
    final = final.status_changed(LedgerAccountStatus.CLOSED, changed_at=_opened_at(1))

    with pytest.raises(InvalidAccountTransitionError):
        final.status_changed(LedgerAccountStatus.ACTIVE, changed_at=_opened_at(2))
    with pytest.raises(InvalidAccountTransitionError):
        final.status_changed(LedgerAccountStatus.CLOSED, changed_at=_opened_at(2))


def test_closing_is_the_ledger_own_and_is_never_reported_by_account_service() -> None:
    with pytest.raises(InvalidAccountTransitionError):
        _provision().status_changed(LedgerAccountStatus.CLOSING, changed_at=_opened_at(1))
