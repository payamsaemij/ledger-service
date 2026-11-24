"""Reservation use cases — holds on part of an account's balance (Issue 10).

What a hold is lives in the domain (``app.domain.ledger.reservations.reservation``);
this module is the transactional work around it. One transaction per call,
and one rule for all of them:

    every change to what an account may use happens while that account's
    row lock is held.

A posting, a new hold, a capture, a release and an expiry all take the
lock first (``get_locked``), so changes to one account are serialised and
``balance - reserved`` can never fall below the floor between two
transactions. The database repeats the rule for whatever slips past the
application: a CHECK on the account, and triggers on the reservations.

Unknown outcomes (a lost response, a retried request) never do damage twice:
- placing a hold is keyed by the caller's ``operation_id``: a retried request
  answers with the hold it placed, whatever state that hold is in now, and
  so does a request that raced another with the same key;
- a capture posts a journal entry under an operation id derived from the
  reservation, so a retried capture answers with the first capture's outcome;
- releasing an already released hold answers "released" again.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from app.application.ledger.holds import expire_due_holds
from app.application.ledger.ports import OperationAlreadyRecordedError, UnitOfWork
from app.application.ledger.post_journal import PostingVerdict
from app.domain.ledger import (
    AccountNotProvisionedError,
    AccountReference,
    CaptureExceedsHoldError,
    InvalidCaptureEntryError,
    InvalidReservationError,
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

logger = logging.getLogger(__name__)

_CAPTURE_SUFFIX = ":capture"


def capture_operation_id(reservation_id: UUID) -> OperationId:
    """The journal operation id of a reservation's capture.

    Derived from the reservation, so it is the same on every retry: the
    posting's idempotency record answers a repeated capture.
    """
    return OperationId(f"{reservation_id}{_CAPTURE_SUFFIX}")


@dataclass(frozen=True, slots=True)
class ReserveFundsCommand:
    """A request to hold ``amount`` of ``account`` until ``expires_at``."""

    operation_id: OperationId
    account: AccountReference
    amount: Money
    expires_at: datetime
    reason: str | None = None
    reference: str | None = None


@dataclass(frozen=True, slots=True)
class ReservationResult:
    """A reservation's current state, and whether this call was a replay."""

    reservation: Reservation
    replayed: bool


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


class ReserveFundsHandler:
    """Places a hold, idempotently per ``operation_id``."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(
        self, command: ReserveFundsCommand, *, now: datetime | None = None
    ) -> ReservationResult:
        now = now or datetime.now(UTC)
        fingerprint = RequestFingerprint.of_reservation(
            command.account, command.amount.amount, command.expires_at
        )

        with self._uow as uow:
            existing = uow.reservations.get_by_operation(command.operation_id)
            if existing is not None:
                existing.require_same_request(fingerprint)
                uow.rollback()
                return ReservationResult(existing, replayed=True)

            locked = uow.accounts.get_locked({command.account})
            if command.account not in locked:
                uow.rollback()
                raise AccountNotProvisionedError(str(command.account))
            # Holds whose time has passed stop counting before this one is
            # checked against what the account has available.
            accounts, _ = expire_due_holds(uow, locked, now)

            # The account lock serialises holds on one account: a request that
            # raced another with the same operation id finds, now that it
            # holds the lock, the hold the winner placed.
            winner = uow.reservations.get_by_operation(command.operation_id)
            if winner is not None:
                winner.require_same_request(fingerprint)
                uow.rollback()
                return ReservationResult(winner, replayed=True)

            reservation = Reservation.place(
                account=command.account,
                amount=command.amount,
                expires_at=command.expires_at,
                operation_id=command.operation_id,
                now=now,
                reason=command.reason,
                reference=command.reference,
            )
            uow.accounts.save(accounts[command.account].reserve(command.amount))
            uow.reservations.add(reservation)
            uow.reservations.record(
                reservation.change_record(from_status=None, reason=reservation.reason)
            )
            try:
                uow.commit()
            except OperationAlreadyRecordedError:
                # The same operation id raced on another account, where this
                # lock does not serialise: nothing of this transaction was written.
                uow.rollback()
            else:
                return ReservationResult(reservation, replayed=False)

        return self._replay(command.operation_id, fingerprint)

    def _replay(self, operation_id: OperationId, fingerprint: RequestFingerprint) -> ReservationResult:
        """Answer from the hold that won a race for this operation id."""
        with self._uow as uow:
            winner = uow.reservations.get_by_operation(operation_id)
            if winner is None:
                raise OperationAlreadyRecordedError(
                    f"operation {operation_id} lost the race but no hold is visible"
                )
            winner.require_same_request(fingerprint)
            uow.rollback()
            return ReservationResult(winner, replayed=True)


class CaptureReservationHandler:
    """Takes held funds by posting a journal entry, once per reservation."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(
        self, command: CaptureReservationCommand, *, now: datetime | None = None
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


class ReleaseReservationHandler:
    """Lifts a hold; nothing moves."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(
        self, reservation_id: UUID, *, reason: str, now: datetime | None = None
    ) -> ReservationResult:
        now = now or datetime.now(UTC)
        reason = reason.strip()
        if not reason:
            raise InvalidReservationError("a release must say why")

        with self._uow as uow:
            held_account = uow.reservations.account_of(reservation_id)
            if held_account is None:
                uow.rollback()
                raise ReservationNotFoundError(reservation_id)

            locked = uow.accounts.get_locked({held_account})
            accounts, _ = expire_due_holds(uow, locked, now)

            fresh = uow.reservations.get(reservation_id)
            if fresh is None:
                uow.rollback()
                raise ReservationNotFoundError(reservation_id)
            if fresh.status is ReservationStatus.RELEASED:
                uow.rollback()
                return ReservationResult(fresh, replayed=True)
            if fresh.status is not ReservationStatus.ACTIVE:
                uow.commit()  # keep the expiry the pass may just have performed
                raise ReservationNotActiveError(reservation_id, fresh.status.value)

            reservation = fresh.release(now=now)
            uow.reservations.save(reservation)
            uow.reservations.record(
                reservation.change_record(
                    from_status=ReservationStatus.ACTIVE, reason=reason
                )
            )
            uow.accounts.save(accounts[held_account].unreserve(fresh.amount))
            uow.commit()
            return ReservationResult(reservation, replayed=False)


class ExpireReservationsHandler:
    """Ends every hold whose time has passed, one account per transaction.

    The periodic sweep of the service. It exists for accounts nothing else
    touches: the write paths end expired holds themselves (see
    ``app.application.ledger.holds``), so this only keeps reads of a quiet
    account's available balance from staying stale.
    """

    def __init__(self, uow_factory: Callable[[], UnitOfWork]) -> None:
        self._uow_factory = uow_factory

    def handle(self, *, now: datetime | None = None) -> tuple[Reservation, ...]:
        """One pass over every account with due holds; what the pass ended."""
        now = now or datetime.now(UTC)
        with self._uow_factory() as uow:
            references = uow.reservations.accounts_with_due(now=now)
            uow.rollback()

        expired: list[Reservation] = []
        for reference in references:
            try:
                expired.extend(self._expire_on(reference, now))
            except Exception:  # noqa: BLE001 - one bad account must not stop the sweep
                logger.exception(
                    "expiring the holds of account %s failed; continuing the sweep", reference
                )
        return tuple(expired)

    def _expire_on(self, reference: AccountReference, now: datetime) -> tuple[Reservation, ...]:
        with self._uow_factory() as uow:
            locked = uow.accounts.get_locked({reference})
            if reference not in locked:
                return ()
            _, expired = expire_due_holds(uow, locked, now)
            if expired:
                uow.commit()
            else:  # ended by someone else between the listing and the lock
                uow.rollback()
            return expired


async def run_reservation_sweep(
    service: ExpireReservationsHandler, interval_seconds: float
) -> None:
    """The periodic lifespan task: one expiry pass every interval, forever.

    The synchronous pass runs off the event loop (``to_thread``), so request
    handling never waits on it. A failing pass is logged and the next
    interval runs again — the loop itself never dies.

    On shutdown the loop stops, but a pass that is already running is left
    to finish: its thread cannot be interrupted, and it must not go on
    working after the application has disposed its database engine. Each
    account it handles is a transaction of its own, so finishing is safe.
    """
    while True:
        await asyncio.sleep(interval_seconds)
        running = asyncio.ensure_future(asyncio.to_thread(service.handle))
        try:
            expired = await asyncio.shield(running)
        except asyncio.CancelledError:
            # Shutdown while a pass is in flight: wait for it, then stop.
            await asyncio.wait({running})
            if not running.cancelled():
                running.exception()  # retrieved here: it is not this loop's to log
            raise
        except Exception:  # noqa: BLE001 - keep the loop alive no matter what
            logger.exception("reservation sweep cycle failed; retrying next interval")
        else:
            if expired:
                logger.info("reservation sweep: ended %d expired hold(s)", len(expired))
