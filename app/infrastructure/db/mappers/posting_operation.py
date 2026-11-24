"""Posting operations: domain object to ORM row and back."""

from app.domain.ledger.journal.fingerprint import RequestFingerprint
from app.domain.ledger.journal.posting_operation import PostingOperation, RejectionReason
from app.domain.ledger.value_objects.operation_id import OperationId
from app.infrastructure.db.models.posting_operation import PostingOperationModel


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
