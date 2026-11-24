"""Reservations and their audit trail: domain object to ORM rows and back."""

from app.domain.ledger.journal.fingerprint import RequestFingerprint
from app.domain.ledger.reservations.reservation import (
    Reservation,
    ReservationChange,
    ReservationStatus,
)
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.currency import Currency
from app.domain.ledger.value_objects.money import Money
from app.domain.ledger.value_objects.operation_id import OperationId
from app.infrastructure.db.models.reservation import (
    ReservationHistoryModel,
    ReservationModel,
)


def apply_reservation(model: ReservationModel, reservation: Reservation) -> ReservationModel:
    """Write every reservation field onto ``model`` and return it."""
    model.reservation_id = reservation.reservation_id
    model.account_reference = str(reservation.account)
    model.operation_id = str(reservation.operation_id)
    model.request_fingerprint = reservation.request_fingerprint.value
    model.currency = reservation.amount.currency.value
    model.amount = reservation.amount.amount
    model.status = reservation.status.value
    model.expires_at = reservation.expires_at
    model.created_at = reservation.created_at
    model.ended_at = reservation.ended_at
    model.captured_amount = _amount_or_none(reservation.captured_amount)
    model.journal_entry_id = reservation.journal_entry_id
    model.reason = reservation.reason
    model.reference = reservation.reference
    return model


def reservation_to_model(reservation: Reservation) -> ReservationModel:
    return apply_reservation(ReservationModel(), reservation)


def reservation_from_model(model: ReservationModel) -> Reservation:
    currency = Currency(model.currency)
    return Reservation(
        reservation_id=model.reservation_id,
        account=AccountReference(model.account_reference),
        amount=Money(model.amount, currency),
        status=ReservationStatus(model.status),
        expires_at=model.expires_at,
        created_at=model.created_at,
        operation_id=OperationId(model.operation_id),
        request_fingerprint=RequestFingerprint(model.request_fingerprint),
        captured_amount=(
            None if model.captured_amount is None else Money(model.captured_amount, currency)
        ),
        journal_entry_id=model.journal_entry_id,
        ended_at=model.ended_at,
        reason=model.reason,
        reference=model.reference,
    )


def change_to_model(change: ReservationChange) -> ReservationHistoryModel:
    return ReservationHistoryModel(
        reservation_id=change.reservation_id,
        account_reference=str(change.account),
        from_status=None if change.from_status is None else change.from_status.value,
        to_status=change.to_status.value,
        amount=change.amount.amount,
        changed_at=change.changed_at,
        reason=change.reason,
    )


def _amount_or_none(money: Money | None) -> int | None:
    return None if money is None else money.amount
