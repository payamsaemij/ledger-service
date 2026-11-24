"""Translations between the domain objects and the ORM models.

The domain never sees SQLAlchemy: repositories hand domain objects in and
out, and these functions do the field-by-field copying. Every "from model"
translation rebuilds the domain object through its normal constructor, so
reading a row re-validates its invariants (an unbalanced entry could not
even be loaded).
"""

from app.domain.ledger.accounts.account import LedgerAccount, LedgerAccountStatus
from app.domain.ledger.journal.fingerprint import RequestFingerprint
from app.domain.ledger.journal.journal import JournalEntry, JournalLine
from app.domain.ledger.journal.posting_operation import PostingOperation, RejectionReason
from app.domain.ledger.reservations.reservation import (
    Reservation,
    ReservationChange,
    ReservationStatus,
)
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.currency import Currency
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money
from app.domain.ledger.value_objects.operation_id import OperationId
from app.infrastructure.db.models.account import LedgerAccountModel
from app.infrastructure.db.models.journal import JournalEntryModel, JournalLineModel
from app.infrastructure.db.models.posting_operation import PostingOperationModel
from app.infrastructure.db.models.reservation import (
    ReservationHistoryModel,
    ReservationModel,
)

# --- ledger accounts ---------------------------------------------------------


def account_to_model(account: LedgerAccount) -> LedgerAccountModel:
    return LedgerAccountModel(
        reference=str(account.reference),
        control_code=account.control_code,
        normal_balance=account.normal_balance.value,
        currency=account.currency.value,
        balance=account.balance.amount,
        reserved=account.reserved.amount,
        min_balance=account.min_balance.amount,
        status=account.status.value,
        bank_account_id=account.bank_account_id,
    )


def account_from_model(model: LedgerAccountModel) -> LedgerAccount:
    currency = Currency(model.currency)
    return LedgerAccount(
        reference=AccountReference(model.reference),
        control_code=model.control_code,
        # The normal balance is whatever the account was provisioned with:
        # a later reclassification of its control account never rewrites
        # the meaning of the history posted under the old one.
        normal_balance=Direction(model.normal_balance),
        currency=currency,
        balance=Money(model.balance, currency),
        reserved=Money(model.reserved, currency),
        min_balance=Money(model.min_balance, currency),
        status=LedgerAccountStatus(model.status),
        bank_account_id=model.bank_account_id,
    )


# --- journal -----------------------------------------------------------------


def entry_to_model(entry: JournalEntry) -> JournalEntryModel:
    return JournalEntryModel(
        entry_id=entry.entry_id,
        operation_id=str(entry.operation_id),
        currency=entry.lines[0].amount.currency.value,
        posted_at=entry.posted_at,
        reverses_entry_id=entry.reverses_entry_id,
        lines=[
            JournalLineModel(
                line_no=number,
                entry_id=entry.entry_id,
                posted_at=entry.posted_at,
                account_reference=str(line.account),
                direction=line.direction.value,
                amount=line.amount.amount,
            )
            for number, line in enumerate(entry.lines, start=1)
        ],
    )


def entry_from_model(model: JournalEntryModel) -> JournalEntry:
    currency = Currency(model.currency)
    return JournalEntry(
        entry_id=model.entry_id,
        operation_id=OperationId(model.operation_id),
        lines=tuple(
            JournalLine(
                AccountReference(line.account_reference),
                Direction(line.direction),
                Money(line.amount, currency),
            )
            for line in model.lines
        ),
        posted_at=model.posted_at,
        reverses_entry_id=model.reverses_entry_id,
    )


# --- posting operations ------------------------------------------------------


def operation_to_model(operation: PostingOperation) -> PostingOperationModel:
    return PostingOperationModel(
        operation_id=str(operation.operation_id),
        request_fingerprint=operation.request_fingerprint.value,
        recorded_at=operation.recorded_at,
        journal_entry_id=operation.journal_entry_id,
        rejection_reason=None
        if operation.rejection_reason is None
        else operation.rejection_reason.value,
        rejection_detail=operation.rejection_detail,
    )


def operation_from_model(model: PostingOperationModel) -> PostingOperation:
    return PostingOperation(
        operation_id=OperationId(model.operation_id),
        request_fingerprint=RequestFingerprint(model.request_fingerprint),
        recorded_at=model.recorded_at,
        journal_entry_id=model.journal_entry_id,
        rejection_reason=None
        if model.rejection_reason is None
        else RejectionReason(model.rejection_reason),
        rejection_detail=model.rejection_detail,
    )

# --- reservations --------------------------------------------------------------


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
