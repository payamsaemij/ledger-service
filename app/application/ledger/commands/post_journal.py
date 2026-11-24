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

Concurrency: two requests racing with the same operation id may both
pass step 1. The loser is stopped by the operation-id uniqueness
constraint at commit; its whole transaction rolls back (no second
posting) and it replays the winner's recorded outcome.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from uuid import UUID

from app.application.ledger.exceptions import OperationAlreadyRecordedError
from app.application.ledger.expiry import expire_due_holds
from app.application.ledger.ports import UnitOfWork
from app.domain.ledger.accounts.exceptions import (
    AccountNotProvisionedError,
    FloorBreachError,
    InactiveAccountError,
)
from app.domain.ledger.journal.fingerprint import RequestFingerprint
from app.domain.ledger.journal.journal import JournalEntry, JournalLine
from app.domain.ledger.journal.posting import apply_entry
from app.domain.ledger.journal.posting_operation import PostingOperation, RejectionReason
from app.domain.ledger.value_objects.operation_id import OperationId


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
class PostJournalCommand:
    """A request to post one balanced journal under a caller-minted operation id."""

    operation_id: OperationId
    lines: tuple[JournalLine, ...]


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


class PostJournalHandler:
    """Executes one idempotent posting."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(self, command: PostJournalCommand) -> PostingResult:
        fingerprint = RequestFingerprint.of(command.lines)

        with self._uow as uow:
            recorded = uow.operations.get(command.operation_id)
            if recorded is not None:
                recorded.require_same_request(fingerprint)
                uow.rollback()
                return _result_of(recorded, replayed=True)

            # A malformed request raises here and records nothing.
            entry = JournalEntry.post(command.operation_id, command.lines)
            references = {line.account for line in entry.lines}
            locked = uow.accounts.get_locked(references)
            # The locks are held: read the clock NOW and nowhere earlier.
            # Postings on one account are serialised by its row lock, so
            # entries stamped at this point are ordered exactly as their
            # movements were applied — and a statement (which follows
            # posted_at) shows the balances the account really went through.
            now = datetime.now(UTC)
            # Holds whose time has passed stop counting first, so the entry is
            # checked against what each account really has AVAILABLE (money
            # held by active reservations is not this posting's to take).
            accounts, _ = expire_due_holds(uow, locked, now)
            entry = entry.stamped(now)

            try:
                applied = apply_entry(entry, accounts.values())
            except _REFUSED_BY_ACCOUNT_STATE as error:
                operation = PostingOperation.rejected(
                    command.operation_id,
                    fingerprint,
                    _rejection_reason_for(error),
                    str(error),
                )
            else:
                for account in applied.accounts:
                    uow.accounts.save(account)
                uow.journal.add(applied.entry)
                operation = PostingOperation.posted(
                    command.operation_id, fingerprint, applied.entry.entry_id
                )

            uow.operations.add(operation)
            try:
                uow.commit()
            except OperationAlreadyRecordedError:
                # The unique-race loser: nothing of this transaction was written.
                uow.rollback()
            else:
                return _result_of(operation, replayed=False)

        return self._replay(command.operation_id, fingerprint)

    def _replay(
        self, operation_id: OperationId, fingerprint: RequestFingerprint
    ) -> PostingResult:
        """Answer from the record the race winner committed."""
        with self._uow as uow:
            recorded = uow.operations.get(operation_id)
            if recorded is None:
                raise OperationAlreadyRecordedError(
                    f"operation {operation_id} lost the race but no record is visible"
                )
            recorded.require_same_request(fingerprint)
            uow.rollback()
            return _result_of(recorded, replayed=True)


def _rejection_reason_for(error: Exception) -> RejectionReason:
    if isinstance(error, FloorBreachError):
        return RejectionReason.INSUFFICIENT_FUNDS
    return RejectionReason.ACCOUNT_INELIGIBLE


def _result_of(operation: PostingOperation, *, replayed: bool) -> PostingResult:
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
