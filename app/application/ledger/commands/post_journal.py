"""Post-journal use case — the idempotent financial posting.

One unit of work (one database transaction) per call:

1. Idempotency lookup. A recorded operation answers with its RECORDED
   outcome — never a second posting. The same id with a different
   request is a conflict, never a silent replay.
2. Request validation. ``JournalEntry.post`` enforces the accounting
   invariants; a malformed request raises and records nothing.
3. Apply. The touched accounts are loaded (locked, in the real unit of
   work), holds on them whose time has passed are ended, and the entry is
   applied through the domain service — against what each account has
   AVAILABLE, so held money cannot be spent.
4. Persist everything together — journal entry, new balances and the
   operation record — or nothing.

What gets recorded, and why it matters:
- posted: journal + balances + operation, in one transaction.
- refused by account state (funds, status, unknown account): the
  rejection is recorded and no balance moves. The outcome of an
  operation id is final, so every replay is honest.
- malformed: nothing.

Steps 3 and 4 are the ending every posting shares, with the reversal and
the adjustment use cases too: ``app.application.ledger.posting``.

Concurrency: two requests racing with the same operation id may both
pass step 1. The loser is stopped by the operation-id uniqueness
constraint at commit; its whole transaction rolls back (no second
posting) and it replays the winner's recorded outcome.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from app.application.ledger.ports import PostingMetrics, UnitOfWork
from app.application.ledger.posting import (
    PostingResult,
    post_under_locks,
    recorded_outcome,
    replay_outcome,
    tell,
)
from app.domain.ledger import (
    JournalEntry,
    JournalLine,
    OperationId,
    PostingKind,
    RequestFingerprint,
)


@dataclass(frozen=True, slots=True)
class PostJournalCommand:
    """A request to post one balanced journal under a caller-minted operation id."""

    operation_id: OperationId
    lines: tuple[JournalLine, ...]
    #: Which of the bank's operations the entry books, when it books one.
    kind: PostingKind | None = None


class PostJournalHandler:
    """Executes one idempotent posting."""

    def __init__(self, uow: UnitOfWork, *, metrics: PostingMetrics | None = None) -> None:
        self._uow = uow
        self._metrics = metrics

    def handle(self, command: PostJournalCommand) -> PostingResult:
        result = self._post(command)
        tell(self._metrics, result.verdict, replayed=result.replayed)
        return result

    def _post(self, command: PostJournalCommand) -> PostingResult:
        fingerprint = RequestFingerprint.of(command.lines)

        with self._uow as uow:
            recorded = recorded_outcome(uow, command.operation_id, fingerprint)
            if recorded is not None:
                return recorded

            # A malformed request raises here and records nothing.
            entry = JournalEntry.post(command.operation_id, command.lines, kind=command.kind)
            locked = uow.accounts.get_locked({line.account for line in entry.lines})
            # The locks are held: read the clock NOW and nowhere earlier.
            # Postings on one account are serialised by its row lock, so
            # entries stamped at this point are ordered exactly as their
            # movements were applied — and a statement (which follows
            # posted_at) shows the balances the account really went through.
            now = datetime.now(UTC)
            result = post_under_locks(uow, entry, locked, now, fingerprint=fingerprint)
            if result is not None:
                return result

        return replay_outcome(self._uow, command.operation_id, fingerprint)
