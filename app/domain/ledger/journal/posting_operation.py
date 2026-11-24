"""PostingOperation — the durable idempotency record of a financial command.

One record per operation id, written in the SAME transaction as the
posting it guards. Its outcome is FINAL:

- posted: the journal entry id is recorded; any re-presentation returns
  that outcome and never posts again.
- rejected: a valid request refused by account state (funds, status,
  unknown account). The rejection is recorded too, so the outcome of an
  operation id can never flip — a caller told "INSUFFICIENT_FUNDS" will
  never see that same id post later. Retrying a refused business
  operation is a NEW operation id (caller policy).

Malformed requests never reach this record: they are refused before it.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Self
from uuid import UUID

from app.domain.ledger.journal.exceptions import (
    OperationRequestMismatchError,
    PostingOperationError,
)
from app.domain.ledger.journal.fingerprint import RequestFingerprint
from app.domain.ledger.value_objects.operation_id import OperationId


class RejectionReason(str, Enum):
    """Why a valid posting was refused. Values are the published contract."""

    INSUFFICIENT_FUNDS = "INSUFFICIENT_FUNDS"
    ACCOUNT_INELIGIBLE = "ACCOUNT_INELIGIBLE"


@dataclass(frozen=True, slots=True)
class PostingOperation:
    """What finally happened to one operation id."""

    operation_id: OperationId
    request_fingerprint: RequestFingerprint
    recorded_at: datetime
    journal_entry_id: UUID | None = None
    rejection_reason: RejectionReason | None = None
    rejection_detail: str | None = None

    def __post_init__(self) -> None:
        if (self.journal_entry_id is None) == (self.rejection_reason is None):
            raise PostingOperationError(
                f"operation {self.operation_id} must be either posted or rejected,"
                " exactly one"
            )

    @classmethod
    def posted(
        cls,
        operation_id: OperationId,
        request_fingerprint: RequestFingerprint,
        journal_entry_id: UUID,
        *,
        recorded_at: datetime | None = None,
    ) -> Self:
        return cls(
            operation_id=operation_id,
            request_fingerprint=request_fingerprint,
            recorded_at=recorded_at or datetime.now(UTC),
            journal_entry_id=journal_entry_id,
        )

    @classmethod
    def rejected(
        cls,
        operation_id: OperationId,
        request_fingerprint: RequestFingerprint,
        reason: RejectionReason,
        detail: str,
        *,
        recorded_at: datetime | None = None,
    ) -> Self:
        return cls(
            operation_id=operation_id,
            request_fingerprint=request_fingerprint,
            recorded_at=recorded_at or datetime.now(UTC),
            rejection_reason=reason,
            rejection_detail=detail,
        )

    @property
    def is_posted(self) -> bool:
        return self.journal_entry_id is not None

    def require_same_request(self, fingerprint: RequestFingerprint) -> None:
        """Refuse a replay that is not the recorded request."""
        if fingerprint != self.request_fingerprint:
            raise OperationRequestMismatchError(str(self.operation_id))
