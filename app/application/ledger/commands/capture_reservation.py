"""Capturing a hold — taking held funds through one balanced journal entry.

The entry is posted under an operation id derived from the reservation, so
a retried capture answers with the first capture's outcome. Like every
change to what an account may use, it happens under that account's row lock
(see ``reserve_funds``).
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from app.application.ledger.exceptions import OperationAlreadyRecordedError
from app.application.ledger.expiry import expire_due_holds
from app.application.ledger.ports import PostingMetrics, UnitOfWork
from app.application.ledger.posting import PostingVerdict, tell
from app.domain.ledger import (
    AccountNotProvisionedError,
    CaptureExceedsHoldError,
    InvalidCaptureEntryError,
    JournalEntry,
    JournalLine,
    Money,
    OperationId,
    PostingOperation,
    RequestFingerprint,
    Reservation,
    ReservationNotActiveError,
    ReservationNotFoundError,
    ReservationStatus,
    apply_entry,
    net_movement,
)

_CAPTURE_SUFFIX = ":capture"


def capture_operation_id(reservation_id: UUID) -> OperationId:
    """The journal operation id of a reservation's capture.

    Derived from the reservation, so it is the same on every retry: the
    posting's idempotency record answers a repeated capture.
    """
    return OperationId(f"{reservation_id}{_CAPTURE_SUFFIX}")


@dataclass(frozen=True, slots=True)
class CaptureReservationCommand:
    """A request to take held funds through one balanced journal entry."""

    reservation_id: UUID
    lines: tuple[JournalLine, ...]


@dataclass(frozen=True, slots=True)
class CaptureResult:
    """What a capture did: the reservation, the verdict of its posting, the entry."""

    reservation: Reservation
    verdict: PostingVerdict
    journal_entry_id: UUID
    replayed: bool


class CaptureReservationHandler:
    """Takes held funds by posting a journal entry, once per reservation."""

    def __init__(self, uow: UnitOfWork, *, metrics: PostingMetrics | None = None) -> None:
        self._uow = uow
        self._metrics = metrics

    def handle(
        self, command: CaptureReservationCommand, *, now: datetime | None = None
    ) -> CaptureResult:
        result = self._capture(command, now=now)
        tell(self._metrics, result.verdict, replayed=result.replayed)
        return result

    def _capture(
        self, command: CaptureReservationCommand, *, now: datetime | None
    ) -> CaptureResult:
        now = now or datetime.now(UTC)
        operation_id = capture_operation_id(command.reservation_id)
        fingerprint = RequestFingerprint.of(command.lines)
        # A malformed entry raises here and records nothing; the hold stays.
        entry = JournalEntry.post(operation_id, command.lines)

        with self._uow as uow:
            # Before the lock: only the account is looked up, never the row.
            held_account = uow.reservations.account_of(command.reservation_id)
            if held_account is None:
                uow.rollback()
                raise ReservationNotFoundError(command.reservation_id)

            references = {line.account for line in entry.lines} | {held_account}
            locked = uow.accounts.get_locked(references)
            if held_account not in locked:
                uow.rollback()
                raise AccountNotProvisionedError(str(held_account))
            accounts, _ = expire_due_holds(uow, locked, now)

            # Now that the account is locked, a real read of the row.
            fresh = uow.reservations.get(command.reservation_id)
            if fresh is None:
                uow.rollback()
                raise ReservationNotFoundError(command.reservation_id)
            if fresh.status is ReservationStatus.CAPTURED:
                return self._replayed(uow, fresh, operation_id, fingerprint)
            if fresh.status is not ReservationStatus.ACTIVE:
                # The pass above may just have ended it because its time had
                # passed: keep that expiry, then report the hold as it stands.
                uow.commit()
                raise ReservationNotActiveError(command.reservation_id, fresh.status.value)

            account = accounts[held_account]
            movement = net_movement(account.normal_balance, entry.lines_for(held_account))
            if movement >= 0:
                uow.rollback()
                raise InvalidCaptureEntryError()
            captured = -movement
            if captured > fresh.amount.amount:
                uow.rollback()
                raise CaptureExceedsHoldError(captured, fresh.amount.amount)

            entry = entry.stamped(now)
            # The hold is consumed first: the entry is then checked against
            # what the account has available once that hold is gone.
            consumed = dict(accounts)
            consumed[held_account] = account.unreserve(fresh.amount)
            applied = apply_entry(entry, consumed.values())
            for changed in applied.accounts:
                uow.accounts.save(changed)
            uow.journal.add(applied.entry)

            reservation = fresh.capture(
                Money(captured, fresh.amount.currency), applied.entry.entry_id, now=now
            )
            uow.reservations.save(reservation)
            uow.reservations.record(
                reservation.change_record(
                    from_status=ReservationStatus.ACTIVE,
                    reason=f"captured {captured} of {fresh.amount.amount}",
                )
            )
            uow.operations.add(
                PostingOperation.posted(operation_id, fingerprint, applied.entry.entry_id)
            )
            try:
                uow.commit()
            except OperationAlreadyRecordedError:
                # Nothing of this transaction was written.
                uow.rollback()
            else:
                return CaptureResult(
                    reservation, PostingVerdict.POSTED, applied.entry.entry_id, replayed=False
                )

        with self._uow as uow:
            fresh = uow.reservations.get(command.reservation_id)
            if fresh is None:
                uow.rollback()
                raise ReservationNotFoundError(command.reservation_id)
            return self._replayed(uow, fresh, operation_id, fingerprint)

    @staticmethod
    def _replayed(
        uow: UnitOfWork,
        reservation: Reservation,
        operation_id: OperationId,
        fingerprint: RequestFingerprint,
    ) -> CaptureResult:
        """Answer a repeated capture from what the first one recorded."""
        recorded = uow.operations.get(operation_id)
        if recorded is None or recorded.journal_entry_id is None:
            uow.rollback()
            raise RuntimeError(
                f"reservation {reservation.reservation_id} is CAPTURED but its posting"
                " is not recorded"
            )
        recorded.require_same_request(fingerprint)
        uow.rollback()
        return CaptureResult(
            reservation, PostingVerdict.DUPLICATE, recorded.journal_entry_id, replayed=True
        )
