"""The vocabulary shared by every ledger test suite."""

from uuid import uuid4

from app.domain.ledger import (
    AccountReference,
    Currency,
    Direction,
    JournalLine,
    Money,
    OperationId,
)

ALICE = AccountReference("901019700101123456")
BOB = AccountReference("902019850522678907")
FEE = AccountReference.fee_income()
RAIL = AccountReference.external_settlement()
CASH = AccountReference.cash()


def irr(amount: int) -> Money:
    return Money(amount, Currency.IRR)


def line(account: AccountReference, direction: Direction, amount: int) -> JournalLine:
    return JournalLine(account, direction, irr(amount))


def operation() -> OperationId:
    return OperationId(f"{uuid4()}:execute")


def transfer_lines(*, amount: int = 100, fee: int = 25) -> tuple[JournalLine, ...]:
    """Alice sends ``amount`` to Bob in-bank and pays ``fee`` for it."""
    return (
        line(ALICE, Direction.DEBIT, amount + fee),
        line(BOB, Direction.CREDIT, amount),
        line(FEE, Direction.CREDIT, fee),
    )
