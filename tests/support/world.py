"""Building and funding a test world the way production would: through the journal."""

from collections.abc import Callable
from dataclasses import dataclass

from app.application.ledger.ports import UnitOfWork
from app.application.ledger.post_journal import PostJournalCommand, PostJournalHandler
from app.domain.ledger import (
    AccountReference,
    Direction,
    LedgerAccount,
    OperationId,
    default_chart,
    own_accounts,
)
from tests.support.ledger import ALICE, BOB, CASH, FEE, line, operation

#: Opening balances of the world every posting test starts from.
WORLD = {ALICE: 1_000, BOB: 0, FEE: 0}


@dataclass(frozen=True)
class FundedWorld:
    """What funding a world wrote to the journal; the tests' own postings come on top."""

    entries: int
    lines: int


def fund(
    handler_factory: Callable[[], PostJournalHandler],
    balances: dict[AccountReference, int],
) -> int:
    """Credit every funded account from the bank's cash, in one balanced entry.

    Accounts open at zero in this ledger, so a test world gets its money the
    only way money can arrive: a journal entry (debit cash, credit each
    funded account). The ledger's own accounts must be there already, as
    the application opens them when it starts (``provision`` does it here).
    Returns the number of journal entries written.
    """
    funded = {reference: amount for reference, amount in balances.items() if amount}
    if not funded:
        return 0
    handler_factory().handle(
        PostJournalCommand(
            OperationId(f"fund:{operation()}"),
            (
                line(CASH, Direction.DEBIT, sum(funded.values())),
                *(
                    line(reference, Direction.CREDIT, amount)
                    for reference, amount in funded.items()
                ),
            ),
        )
    )
    return 1


def provision(uow_factory: Callable[[], UnitOfWork], *rows: LedgerAccount) -> None:
    """Store the accounts the ledger does not have yet, in one committed transaction.

    An account that is there already is left exactly as it is: the
    application itself opens the ledger's own accounts when it starts.
    """
    with uow_factory() as uow:
        for account in rows:
            uow.accounts.add_if_absent(account)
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
    cast = {*balances, ALICE, BOB, *own_accounts()}
    provision(uow_factory, *unfunded(*sorted(cast, key=str)))
    entries = fund(lambda: PostJournalHandler(uow_factory()), balances)
    return FundedWorld(entries=entries, lines=entries * (1 + sum(1 for amount in balances.values() if amount)))
