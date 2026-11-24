"""Provisioning and readers for the ledger integration suite."""

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.application.ledger.ports import UnitOfWork
from app.application.ledger.post_journal import PostJournalHandler
from app.domain.ledger import AccountReference, LedgerAccount, default_chart
from tests.support.ledger import ALICE, BOB, CASH, FEE, RAIL, irr, line, operation, transfer_lines
from tests.support.world import fund

__all__ = [
    "ALICE",
    "BOB",
    "CASH",
    "FEE",
    "FundedWorld",
    "RAIL",
    "WORLD",
    "balance",
    "count",
    "irr",
    "line",
    "open_world",
    "operation",
    "provision",
    "transfer_lines",
    "unfunded",
]

#: Opening balances of the world every posting test starts from.
WORLD = {ALICE: 1_000, BOB: 0, FEE: 0}


@dataclass(frozen=True)
class FundedWorld:
    """What funding a world wrote to the journal; the tests' own postings come on top."""

    entries: int
    lines: int


def provision(uow_factory: Callable[[], UnitOfWork], *rows: LedgerAccount) -> None:
    """Store the accounts in one committed transaction of their own."""
    with uow_factory() as uow:
        for account in rows:
            uow.accounts.add(account)
        uow.commit()


def unfunded(*references: AccountReference) -> tuple[LedgerAccount, ...]:
    """Fresh accounts, still at the zero every account opens with."""
    return tuple(LedgerAccount.provision(reference, default_chart()) for reference in references)


def open_world(
    uow_factory: Callable[[], UnitOfWork], balances: dict[AccountReference, int] | None = None
) -> FundedWorld:
    """Provision the world's accounts and fund them through the journal.

    Accounts open at zero in this ledger, so the money arrives the only way
    it can in production: one balanced entry (debit the bank's cash, credit
    each funded account).
    """
    balances = WORLD if balances is None else balances
    # The standard cast of accounts, plus whatever the test asked for beyond it.
    cast = {*balances, ALICE, BOB, FEE, RAIL, CASH}
    provision(uow_factory, *unfunded(*sorted(cast, key=str)))
    entries = fund(lambda: PostJournalHandler(uow_factory()), balances)
    return FundedWorld(entries=entries, lines=entries * (1 + sum(1 for amount in balances.values() if amount)))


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
    if table not in {
        "ledger_accounts",
        "journal_entries",
        "journal_lines",
        "posting_operations",
        "reservations",
        "reservation_status_history",
    }:
        raise ValueError(f"not a suite table: {table!r}")
    with engine.connect() as connection:
        return int(connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one())
