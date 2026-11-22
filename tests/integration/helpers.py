"""Shared rows and readers for the ledger integration suite."""

from collections.abc import Callable
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import (
    AccountReference,
    Currency,
    Direction,
    JournalLine,
    LedgerAccount,
    Money,
    OperationId,
    default_chart,
)

ALICE = AccountReference("901019700101123456")
BOB = AccountReference("902019850522678907")
FEE = AccountReference.fee_income()
RAIL = AccountReference.external_settlement()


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


def accounts(balances: dict[AccountReference, int]) -> tuple[LedgerAccount, ...]:
    """Provision ACTIVE accounts with the given opening balances."""
    chart = default_chart()
    return tuple(
        LedgerAccount.provision(reference, chart, irr(balance), bank_account_id=uuid4())
        for reference, balance in balances.items()
    )


def provision(uow_factory: Callable[[], UnitOfWork], *rows: LedgerAccount) -> None:
    """Store the accounts in one committed transaction of their own."""
    with uow_factory() as uow:
        for account in rows:
            uow.accounts.add(account)
        uow.commit()


def balance(engine: Engine, reference: AccountReference) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text("SELECT balance FROM ledger_accounts WHERE reference = :reference"),
                {"reference": str(reference)},
            ).scalar_one()
        )


def count(engine: Engine, table: str) -> int:
    """Row count of one of the suite's tables (test isolation checks)."""
    if table not in {"ledger_accounts", "journal_entries", "journal_lines", "posting_operations"}:
        raise ValueError(f"not a suite table: {table!r}")
    with engine.connect() as connection:
        return int(connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one())
