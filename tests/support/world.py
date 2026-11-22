"""Funding a test world the way production would: through the journal."""

from collections.abc import Callable

from app.application.ledger.post_journal import PostJournalCommand, PostJournalHandler
from app.domain.ledger import AccountReference, Direction, OperationId
from tests.support.ledger import CASH, line, operation


def fund(
    handler_factory: Callable[[], PostJournalHandler],
    balances: dict[AccountReference, int],
) -> int:
    """Credit every funded account from the bank's cash, in one balanced entry.

    Accounts open at zero in this ledger, so a test world gets its money the
    only way money can arrive: a journal entry (debit cash, credit each
    funded account). Returns the number of journal entries written.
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
