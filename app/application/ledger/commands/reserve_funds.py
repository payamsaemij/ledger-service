"""Placing a hold — idempotently per ``operation_id``.

One transaction per call, and one rule for every change to what an account
may use: it happens while that account's row lock is held (``get_locked``),
so changes to one account are serialised and ``balance - reserved`` can
never fall below the floor between two transactions. The database repeats
the rule for whatever slips past the application: a CHECK on the account,
and triggers on the reservations.

A hold is keyed by the caller's ``operation_id``: a retried request answers
with the hold it placed, whatever state that hold is in now, and so does a
request that raced another with the same key.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from app.application.ledger.exceptions import OperationAlreadyRecordedError
from app.application.ledger.expiry import expire_due_holds
from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import (
    AccountNotProvisionedError,
    AccountReference,
    Money,
    OperationId,
    RequestFingerprint,
    Reservation,
)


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
