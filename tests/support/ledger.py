"""The vocabulary shared by every ledger test suite."""

from datetime import UTC, datetime
from itertools import count
from uuid import uuid4

from app.domain.ledger import (
    AccountReference,
    Currency,
    Direction,
    JournalLine,
    LedgerAccount,
    LedgerAccountStatus,
    Money,
    OperationId,
)

ALICE = AccountReference("901019700101123456")
BOB = AccountReference("902019850522678907")
FEE = AccountReference.fee_income()
RAIL = AccountReference.external_settlement()
CASH = AccountReference.cash()
LOANS = AccountReference.loans()
INTEREST = AccountReference.interest_income()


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


#: One tick later per status change, so a test never reports a change older
#: than the one before it. The ledger compares those moments to tell a
#: stale event from a fresh one.
_moments = count(1_800_000_000)


def status_changed(account: LedgerAccount, status: LedgerAccountStatus) -> LedgerAccount:
    """The account once Account Service has reported its status is ``status``."""
    return account.status_changed(status, changed_at=datetime.fromtimestamp(next(_moments), UTC))


def blocked(account: LedgerAccount) -> LedgerAccount:
    """The account once Account Service has blocked it: it takes nothing."""
    return status_changed(account, LedgerAccountStatus.BLOCKED)


def active(account: LedgerAccount) -> LedgerAccount:
    """The account once Account Service has reported it ACTIVE again."""
    return status_changed(account, LedgerAccountStatus.ACTIVE)
