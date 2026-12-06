"""Post-operation use case — the bank's operations as the other services ask for them.

This is what ``POST /operations`` runs. Transfer Service or Lending Service
describes what happened under an operation id it minted — a ``Posting``: a
transfer, a transfer out through a payment rail, a loan paid out, a loan
paid back — and the ledger books it. Which accounts the entry moves is the
ledger's own accounting rule (``app.domain.ledger.journal.booking``), never
something the caller sends.

Everything that makes the posting safe is the plain posting's (see
``post_journal``): one transaction, the accounts locked and their lapsed
holds ended first, the entry checked against what each account has
available, and the outcome recorded once under the operation id — so a
request that is repeated replays that outcome and never posts twice.

What is refused before anything is recorded: an operation that cannot be
booked as described — a transfer between one account and itself, one of the
ledger's own accounts given where a customer's belongs, a repayment that is
more interest than it pays. These raise and leave no trace; the caller
corrects the request and uses the same operation id.
"""

from dataclasses import dataclass

from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.ports import PostingMetrics, UnitOfWork
from app.application.ledger.posting import PostingResult
from app.domain.ledger import OperationId
from app.domain.ledger.journal.booking import Posting


@dataclass(frozen=True, slots=True)
class PostOperationCommand:
    """A request to post one of the bank's operations under a caller-minted operation id."""

    operation_id: OperationId
    posting: Posting


class PostOperationHandler:
    """Books one of the bank's operations, idempotently per ``operation_id``."""

    def __init__(self, uow: UnitOfWork, *, metrics: PostingMetrics | None = None) -> None:
        self._post_journal = PostJournalHandler(uow, metrics=metrics)

    def handle(self, command: PostOperationCommand) -> PostingResult:
        posting = command.posting
        return self._post_journal.handle(
            PostJournalCommand(command.operation_id, posting.lines(), kind=posting.kind)
        )
