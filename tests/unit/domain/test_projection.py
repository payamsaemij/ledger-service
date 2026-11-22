"""net_movement — the single rule that turns journal lines into a balance."""

import pytest

from app.domain.ledger import (
    AccountReference,
    Currency,
    Direction,
    JournalLine,
    LedgerAccount,
    Money,
    default_chart,
    net_movement,
)

ALICE = AccountReference("901019700101123456")
FEE = AccountReference.fee_income()
RAIL = AccountReference.external_settlement()
CASH = AccountReference.cash()


def _line(account: AccountReference, direction: Direction, amount: int) -> JournalLine:
    return JournalLine(account, direction, Money(amount, Currency.IRR))


def test_credit_normal_accounts_grow_by_credit() -> None:
    lines = (_line(ALICE, Direction.CREDIT, 100), _line(ALICE, Direction.DEBIT, 30))

    assert net_movement(Direction.CREDIT, lines) == 70


def test_debit_normal_accounts_grow_by_debit() -> None:
    lines = (_line(CASH, Direction.DEBIT, 100), _line(CASH, Direction.CREDIT, 30))

    assert net_movement(Direction.DEBIT, lines) == 70


def test_no_lines_means_no_movement() -> None:
    assert net_movement(Direction.CREDIT, ()) == 0


@pytest.mark.parametrize(
    ("reference", "normal_balance"),
    [
        (ALICE, Direction.CREDIT),
        (FEE, Direction.CREDIT),
        (RAIL, Direction.CREDIT),
        (CASH, Direction.DEBIT),
    ],
)
def test_apply_lines_is_exactly_net_movement(
    reference: AccountReference, normal_balance: Direction
) -> None:
    """The online projection and the rebuild share one rule by construction."""
    lines = (
        _line(reference, normal_balance, 100),
        _line(reference, normal_balance.opposite, 30),
    )
    account = LedgerAccount.provision(reference, default_chart())

    applied = account.apply_lines(lines).balance.amount

    assert applied == account.balance.amount + net_movement(normal_balance, lines)
    assert account.normal_balance is normal_balance
