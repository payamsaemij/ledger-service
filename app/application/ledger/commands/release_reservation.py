"""Releasing a hold — the hold is lifted; nothing moves.

Releasing an already released hold answers "released" again. Like every
change to what an account may use, it happens under that account's row lock
(see ``reserve_funds``).
"""

from datetime import UTC, datetime
from uuid import UUID

from app.application.ledger.commands.reserve_funds import ReservationResult
from app.application.ledger.expiry import expire_due_holds
from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import (
    InvalidReservationError,
    ReservationNotActiveError,
    ReservationNotFoundError,
    ReservationStatus,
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
