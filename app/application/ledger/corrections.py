"""What a correction requires of the entry it corrects.

A correction is a reversal or an adjustment. Both start from an entry
that was really posted, and neither may be applied to an entry that is
already reversed. A reversal has one more condition: the entry must have
no adjustments of its own that are still in force. These are the look-ups
the two correction use cases share.
"""

from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import (
    EntryAlreadyReversedError,
    EntryHasAdjustmentsError,
    JournalEntry,
    OperationId,
    UnknownOperationError,
)


def posted_entry_of(uow: UnitOfWork, operation_id: OperationId) -> JournalEntry:
    """The entry posted under ``operation_id``.

    Raises ``UnknownOperationError`` when nothing was posted under it,
    whether the id was never seen or its request was refused. The caller's
    ``with`` block then rolls back: a request that corrects nothing
    records nothing.
    """
    entry = uow.journal.find_by_operation(operation_id)
    if entry is not None:
        return entry
    recorded = uow.operations.get(operation_id)
    refused = (
        None
        if recorded is None or recorded.rejection_reason is None
        else recorded.rejection_reason.value
    )
    raise UnknownOperationError(str(operation_id), refused)


def unreversed(uow: UnitOfWork, entry: JournalEntry, *, own_operation_id: OperationId) -> bool:
    """Is ``entry`` still there to be corrected? Raises when another operation reversed it.

    Returns ``True`` when nothing reverses ``entry``. Returns ``False``
    when the reversal is recorded under ``own_operation_id``: another
    transaction then won the race for the caller's operation id while this
    request waited for the locks, nothing of this request is written, and
    the caller must answer from that record — which says whether it was
    the same request.

    Ask it while the caller holds the row locks of ``entry``'s accounts:
    every correction of the entry takes the same locks, so a correction
    that was in flight when the caller started waiting is visible here,
    and none can land until the caller's transaction ends.
    """
    reversal = uow.journal.reversal_of(entry.entry_id)
    if reversal is None:
        return True
    if reversal.operation_id == own_operation_id:
        return False
    raise EntryAlreadyReversedError(
        entry.entry_id, reversal.entry_id, str(reversal.operation_id)
    )


def require_no_open_adjustments(
    uow: UnitOfWork, entry: JournalEntry, *, own_operation_id: OperationId
) -> None:
    """Refuse to reverse ``entry`` while it has adjustments that are not reversed.

    Corrections are undone in the opposite of the order they were made.
    Ask it under the same locks as ``unreversed``. An adjustment
    recorded under ``own_operation_id`` is ignored: the caller then loses
    the race for that operation id at commit and answers from the record.
    """
    adjustments = [
        str(adjustment.operation_id)
        for adjustment in uow.journal.open_adjustments_of(entry.entry_id)
        if adjustment.operation_id != own_operation_id
    ]
    if adjustments:
        raise EntryHasAdjustmentsError(entry.entry_id, adjustments)
