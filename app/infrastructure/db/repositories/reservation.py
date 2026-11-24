"""The reservation repository."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, func, select
from sqlalchemy.orm import Session

from app.domain.ledger.reservations.reservation import (
    Reservation,
    ReservationChange,
    ReservationStatus,
)
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.operation_id import OperationId
from app.infrastructure.db.mappers.reservation import (
    apply_reservation,
    change_to_model,
    reservation_from_model,
    reservation_to_model,
)
from app.infrastructure.db.models.reservation import ReservationModel


class SqlAlchemyReservationRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, reservation: Reservation) -> None:
        self._session.add(reservation_to_model(reservation))

    def get(self, reservation_id: UUID) -> Reservation | None:
        model = self._session.get(ReservationModel, reservation_id)
        return None if model is None else reservation_from_model(model)

    def account_of(self, reservation_id: UUID) -> AccountReference | None:
        # A column, not the row: nothing is cached in the session, so a later
        # ``get`` (after the account is locked) really reads the database.
        reference = self._session.scalar(
            select(ReservationModel.account_reference).where(
                ReservationModel.reservation_id == reservation_id
            )
        )
        return None if reference is None else AccountReference(reference)

    def get_by_operation(self, operation_id: OperationId) -> Reservation | None:
        model = self._session.scalar(
            select(ReservationModel).where(ReservationModel.operation_id == str(operation_id))
        )
        return None if model is None else reservation_from_model(model)

    def save(self, reservation: Reservation) -> None:
        """Write a changed reservation onto its row.

        The row's terms are copied too (unchanged, so no UPDATE for them);
        a database trigger refuses any real rewrite of them.
        """
        model = self._session.get(ReservationModel, reservation.reservation_id)
        if model is None:
            raise ValueError(
                f"reservation {reservation.reservation_id} does not exist; it cannot be saved"
            )
        apply_reservation(model, reservation)

    def due_on(self, account: AccountReference, *, now: datetime) -> tuple[Reservation, ...]:
        active = ReservationModel.status == ReservationStatus.ACTIVE.value
        models = self._session.scalars(
            select(ReservationModel)
            .where(
                ReservationModel.account_reference == str(account),
                active,
                ReservationModel.expires_at <= now,
            )
            .order_by(ReservationModel.reservation_id)
        )
        return tuple(reservation_from_model(model) for model in models)

    def accounts_with_due(self, *, now: datetime) -> tuple[AccountReference, ...]:
        references = self._session.scalars(
            select(ReservationModel.account_reference)
            .where(
                ReservationModel.status == ReservationStatus.ACTIVE.value,
                ReservationModel.expires_at <= now,
            )
            .distinct()
        )
        return tuple(AccountReference(reference) for reference in references)

    def held_amounts(self) -> dict[AccountReference, int]:
        # The SQL mirror of the reserved projection: what the account's
        # ACTIVE reservations hold in total.
        totals = self._session.execute(
            select(
                ReservationModel.account_reference,
                func.coalesce(func.sum(ReservationModel.amount).cast(BigInteger), 0),
            )
            .where(ReservationModel.status == ReservationStatus.ACTIVE.value)
            .group_by(ReservationModel.account_reference)
        )
        return {AccountReference(reference): int(total) for reference, total in totals}

    def record(self, change: ReservationChange) -> None:
        self._session.add(change_to_model(change))
