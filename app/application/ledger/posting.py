"""The one way a prepared journal entry becomes a posting.

Three use cases post an entry — a plain posting, a reversal and an
adjustment — and they all end the same way. The touched accounts' lapsed
holds are ended first, the entry is stamped with the moment it is applied
and checked against what each account has AVAILABLE, and then either
everything is written together (the journal entry, the balances and the
operation's outcome) or the refusal is recorded as the operation's final
outcome. Nothing here decides which entry is posted or whether it may be:
that is the use case's job.

This module also holds the vocabulary every operation is answered with:
its verdict and its result.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from uuid import UUID

from app.application.ledger.exceptions import OperationAlreadyRecordedError
from app.application.ledger.expiry import expire_due_holds
from app.application.ledger.ports import PostingMetrics, UnitOfWork
from app.domain.ledger import (
    AccountNotProvisionedError,
    AccountReference,
    FloorBreachError,
    InactiveAccountError,
    JournalEntry,
    LedgerAccount,
    OperationId,
    PostingOperation,
    RejectionReason,
    RequestFingerprint,
    apply_entry,
)


class PostingVerdict(str, Enum):
    """What the ledger answered for an operation. Values are the published contract.

    ``UNAVAILABLE`` and ``TIMEOUT_UNKNOWN`` never appear here: they
    describe a request that got no answer, which by definition has no result.
    """

    POSTED = "POSTED"
    DUPLICATE = "DUPLICATE"
    INSUFFICIENT_FUNDS = "INSUFFICIENT_FUNDS"
    ACCOUNT_INELIGIBLE = "ACCOUNT_INELIGIBLE"


@dataclass(frozen=True, slots=True)
class PostingResult:
    """The final answer for an operation id."""

    verdict: PostingVerdict
    operation_id: OperationId
    journal_entry_id: UUID | None
    detail: str | None
    replayed: bool


#: A valid request refused by the state of an account it touches.
_REFUSED_BY_ACCOUNT_STATE = (
    FloorBreachError,
    InactiveAccountError,
    AccountNotProvisionedError,
)

_VERDICT_FOR: dict[RejectionReason, PostingVerdict] = {
    RejectionReason.INSUFFICIENT_FUNDS: PostingVerdict.INSUFFICIENT_FUNDS,
    RejectionReason.ACCOUNT_INELIGIBLE: PostingVerdict.ACCOUNT_INELIGIBLE,
}


def recorded_outcome(
    uow: UnitOfWork, operation_id: OperationId, fingerprint: RequestFingerprint
) -> PostingResult | None:
    """The answer for an operation id that is already recorded; ``None`` if it is not.

    A recorded operation answers with its RECORDED outcome — never a second
    posting. The same id with a different request is a conflict, never a
    silent replay. The caller's transaction is rolled back: nothing is written.
    """
    recorded = uow.operations.get(operation_id)
    if recorded is None:
        return None
    recorded.require_same_request(fingerprint)
    uow.rollback()
    return outcome_of(recorded, replayed=True)


def post_under_locks(
    uow: UnitOfWork,
    entry: JournalEntry,
    locked: dict[AccountReference, LedgerAccount],
    now: datetime,
    *,
    fingerprint: RequestFingerprint,
) -> PostingResult | None:
    """Apply ``entry`` to accounts whose rows the caller has locked, and record the outcome.

    Either the entry, the new balances and the operation's outcome are
    written together, or — when an account's rules refuse the entry — only
    the refusal is recorded, as that operation id's final outcome.

    Returns the outcome, or ``None`` when another transaction recorded this
    operation id first: nothing of this one was written, and the caller
    must answer from that record. ``now`` is the moment the caller read the
    clock, which must be after it took the locks: entries are stamped with
    the moment they are applied.
    """
    # Holds whose time has passed stop counting first, so the entry is
    # checked against what each account really has AVAILABLE (money held
    # by active reservations is not this posting's to take).
    accounts, _ = expire_due_holds(uow, locked, now)
    entry = entry.stamped(now)

    try:
        applied = apply_entry(entry, accounts.values())
    except _REFUSED_BY_ACCOUNT_STATE as error:
        operation = PostingOperation.rejected(
            entry.operation_id, fingerprint, _rejection_reason_for(error), str(error)
        )
    else:
        for account in applied.accounts:
            uow.accounts.save(account)
        uow.journal.add(applied.entry)
        operation = PostingOperation.posted(entry.operation_id, fingerprint, applied.entry.entry_id)

    uow.operations.add(operation)
    try:
        uow.commit()
    except OperationAlreadyRecordedError:
        # The unique-race loser: nothing of this transaction was written.
        uow.rollback()
        return None
    return outcome_of(operation, replayed=False)


def replay_outcome(
    uow: UnitOfWork, operation_id: OperationId, fingerprint: RequestFingerprint
) -> PostingResult:
    """Answer from the record the race winner committed, in a unit of work of its own."""
    with uow as work:
        recorded = work.operations.get(operation_id)
        if recorded is None:
            raise OperationAlreadyRecordedError(
                f"operation {operation_id} lost the race but no record is visible"
            )
        recorded.require_same_request(fingerprint)
        work.rollback()
        return outcome_of(recorded, replayed=True)


def outcome_of(operation: PostingOperation, *, replayed: bool) -> PostingResult:
    """The result that reports ``operation``'s recorded outcome."""
    reason = operation.rejection_reason
    if reason is not None:
        verdict = _VERDICT_FOR[reason]
    else:
        verdict = PostingVerdict.DUPLICATE if replayed else PostingVerdict.POSTED
    return PostingResult(
        verdict=verdict,
        operation_id=operation.operation_id,
        journal_entry_id=operation.journal_entry_id,
        detail=operation.rejection_detail,
        replayed=replayed,
    )


def tell(metrics: PostingMetrics | None, verdict: PostingVerdict, *, replayed: bool) -> None:
    """Tell the counters how one operation was answered; with no counters, nothing is told.

    A request answered from the record of an earlier one is one ``DUPLICATE``,
    whatever outcome that record holds: the operation was counted when it was
    first answered, and is not counted again as posted or as refused.
    """
    if metrics is not None:
        metrics.counted(PostingVerdict.DUPLICATE.value if replayed else verdict.value)


def _rejection_reason_for(error: Exception) -> RejectionReason:
    if isinstance(error, FloorBreachError):
        return RejectionReason.INSUFFICIENT_FUNDS
    return RejectionReason.ACCOUNT_INELIGIBLE
