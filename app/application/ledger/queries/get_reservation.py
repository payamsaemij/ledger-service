"""Reads one reservation."""

from uuid import UUID

from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import Reservation, ReservationNotFoundError


class GetReservationHandler:
    """Reads one reservation."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(self, reservation_id: UUID) -> Reservation:
        with self._uow as uow:
            reservation = uow.reservations.get(reservation_id)
            uow.rollback()
        if reservation is None:
            raise ReservationNotFoundError(reservation_id)
        return reservation
