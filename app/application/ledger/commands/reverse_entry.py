"""Reversing a posted entry in full — the correction that undoes a posting.

A reversal is a NEW entry; the original is never touched. Every line of
the original is mirrored (the same account and amount on the other side),
the reversal names the entry it undoes, and it says why it was made and
who asked for it.

One unit of work (one database transaction) per call:

1. Idempotency lookup. A recorded operation answers with its RECORDED
   outcome — never a second reversal. The same id with a different
   request is a conflict, never a silent replay.
2. The original. It must be an entry that was really posted, and one that
   is not itself a reversal: a reversal is never undone by reversing it;
   a wrong one is corrected by posting the original entry again.
3. Apply. The original's accounts are loaded and locked and — now that
   the locks are held, and in this order — the entry is checked to be
   still unreversed and to have no adjustment of its own still in force
   (corrections are undone in the opposite of the order they were made).
   Every correction of an entry takes the same locks, so this is where
   corrections racing each other are decided. The mirrored lines are
   then applied like any posting, against what each account has
   AVAILABLE: money that has been spent since cannot be taken back by a
   reversal.
4. Persist everything together — the reversal, the new balances and the
   operation record — or nothing.

Who may reverse: an authenticated internal service, which must say who
asked for the reversal (``requested_by``) and why (``reason``). Both are
kept with the reversal forever.

What gets recorded is what a posting records: a reversal refused by the
state of an account is recorded as that operation id's final outcome, and
retrying it is a NEW operation id (caller policy). A request that is not
valid at all — an unknown operation, a reversal of a reversal, a missing
reason — raises and records nothing.

Duplicate prevention, then, is threefold: a retried request answers with
the recorded outcome; a second reversal of the same entry under another
operation id is refused; and the database allows one reversal per entry.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from app.application.ledger.corrections import (
    posted_entry_of,
    require_no_open_adjustments,
    unreversed,
)
from app.application.ledger.ports import PostingMetrics, UnitOfWork
from app.application.ledger.posting import (
    PostingResult,
    post_under_locks,
    recorded_outcome,
    replay_outcome,
    tell,
)
from app.domain.ledger import JournalEntry, OperationId, RequestFingerprint


@dataclass(frozen=True, slots=True)
class ReverseEntryCommand:
    """A request to undo, in full, the entry posted under ``target_operation_id``."""

    operation_id: OperationId
    target_operation_id: OperationId
    reason: str
    requested_by: str


class ReverseEntryHandler:
    """Reverses a posted entry in full, once."""

    def __init__(self, uow: UnitOfWork, *, metrics: PostingMetrics | None = None) -> None:
        self._uow = uow
        self._metrics = metrics

    def handle(self, command: ReverseEntryCommand) -> PostingResult:
        result = self._reverse(command)
        tell(self._metrics, result.verdict, replayed=result.replayed)
        return result

    def _reverse(self, command: ReverseEntryCommand) -> PostingResult:
        fingerprint = RequestFingerprint.of_reversal(command.target_operation_id)

        with self._uow as uow:
            recorded = recorded_outcome(uow, command.operation_id, fingerprint)
            if recorded is not None:
                return recorded

            # Anything that is not a valid request raises here and records nothing.
            original = posted_entry_of(uow, command.target_operation_id)
            entry = JournalEntry.reverse(
                original,
                command.operation_id,
                reason=command.reason,
                requested_by=command.requested_by,
            )
            locked = uow.accounts.get_locked({line.account for line in original.lines})
            # The locks are held: read the clock NOW and nowhere earlier.
            # Postings on one account are serialised by its row lock, so
            # entries stamped at this point are ordered exactly as their
            # movements were applied — and a statement (which follows
            # posted_at) shows the balances the account really went through.
            now = datetime.now(UTC)
            if unreversed(uow, original, own_operation_id=command.operation_id):
                require_no_open_adjustments(uow, original, own_operation_id=command.operation_id)
                result = post_under_locks(uow, entry, locked, now, fingerprint=fingerprint)
                if result is not None:
                    return result
            # Nothing was written. Either another transaction recorded THIS
            # operation id while this request waited for the locks (it is the
            # reversal the entry already has), or it recorded it first at
            # commit. Either way the record answers.

        return replay_outcome(self._uow, command.operation_id, fingerprint)
