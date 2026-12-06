"""Posting an adjustment — the controlled correction of a posted entry.

A reversal undoes a whole entry; an adjustment corrects part of one: it
gives back a fee that was charged, completes an amount that was posted
short, moves a mistaken amount back. Like a reversal it is a NEW entry
that names the entry it corrects and says why it was made and who asked
for it; the original is never touched.

It is "controlled" because an adjustment is not a free posting that
happens to mention another entry: every one of its lines must be on an
account the original entry touched, and it may not correct an entry that
is a reversal or one that is already reversed (there is nothing left of
such an entry to correct — post a new entry instead).

One unit of work (one database transaction) per call, like a posting:

1. Idempotency lookup. A recorded operation answers with its RECORDED
   outcome; the same id with a different request is a conflict.
2. Validation. ``JournalEntry.adjust`` enforces the accounting invariants
   and the adjustment's own rules; an invalid request raises and records
   nothing.
3. Apply. The accounts are loaded and locked and — now that the locks are
   held — the original is checked to be still unreversed: an adjustment
   touches only the original's accounts, so it takes the same locks as
   any reversal of that entry.
4. Persist everything together, or record the refusal as the operation's
   final outcome (see ``reverse_entry`` and ``post_journal``).

Who may adjust: an authenticated internal service, which must say who
asked for the adjustment and why.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from app.application.ledger.corrections import posted_entry_of, unreversed
from app.application.ledger.ports import PostingMetrics, UnitOfWork
from app.application.ledger.posting import (
    PostingResult,
    post_under_locks,
    recorded_outcome,
    replay_outcome,
    tell,
)
from app.domain.ledger import JournalEntry, JournalLine, OperationId, RequestFingerprint


@dataclass(frozen=True, slots=True)
class PostAdjustmentCommand:
    """A request to correct the entry posted under ``adjusts_operation_id``."""

    operation_id: OperationId
    adjusts_operation_id: OperationId
    lines: tuple[JournalLine, ...]
    reason: str
    requested_by: str


class PostAdjustmentHandler:
    """Posts one adjustment of an earlier entry, idempotently per ``operation_id``."""

    def __init__(self, uow: UnitOfWork, *, metrics: PostingMetrics | None = None) -> None:
        self._uow = uow
        self._metrics = metrics

    def handle(self, command: PostAdjustmentCommand) -> PostingResult:
        result = self._adjust(command)
        tell(self._metrics, result.verdict, replayed=result.replayed)
        return result

    def _adjust(self, command: PostAdjustmentCommand) -> PostingResult:
        fingerprint = RequestFingerprint.of_adjustment(
            command.adjusts_operation_id, command.lines
        )

        with self._uow as uow:
            recorded = recorded_outcome(uow, command.operation_id, fingerprint)
            if recorded is not None:
                return recorded

            original = posted_entry_of(uow, command.adjusts_operation_id)
            # A malformed request raises here and records nothing.
            entry = JournalEntry.adjust(
                original,
                command.operation_id,
                command.lines,
                reason=command.reason,
                requested_by=command.requested_by,
            )
            locked = uow.accounts.get_locked({line.account for line in entry.lines})
            # The locks are held: read the clock NOW and nowhere earlier
            # (the entry is stamped with the moment it is applied).
            now = datetime.now(UTC)
            if unreversed(uow, original, own_operation_id=command.operation_id):
                result = post_under_locks(uow, entry, locked, now, fingerprint=fingerprint)
                if result is not None:
                    return result
            # Nothing was written. Either another transaction recorded THIS
            # operation id while this request waited for the locks (it is the
            # reversal the entry already has), or it recorded it first at
            # commit. Either way the record answers — and refuses this
            # request if it was not the same one.

        return replay_outcome(self._uow, command.operation_id, fingerprint)
