"""HTTP schemas of the operations API.

An operation is anything the ledger answers with a verdict: a posting, a
reversal, an adjustment. The verdicts are the published contract — a
caller maps ``result`` and never parses a message: ``POSTED``,
``DUPLICATE`` (the operation id was already recorded; the body carries its
outcome) and the two refusals by the state of an account.
"""

from uuid import UUID

from pydantic import BaseModel, Field

from app.application.ledger.posting import PostingResult, PostingVerdict
from app.domain.ledger.value_objects.operation_id import OPERATION_ID_PATTERN


class OperationReverseRequest(BaseModel):
    """A request to undo, in full, the entry posted under the operation in the path."""

    operation_id: str = Field(
        pattern=OPERATION_ID_PATTERN,
        description=(
            "Your idempotency key for this reversal. A request repeated with the"
            " same key never reverses twice; it answers with the recorded outcome."
        ),
    )
    reason: str = Field(min_length=1, max_length=500, description="Why the entry is reversed.")
    requested_by: str = Field(
        min_length=1, max_length=128, description="Who asked for the reversal."
    )


class OperationResultRead(BaseModel):
    """The final answer for an operation id."""

    operation_id: str
    result: PostingVerdict
    #: The entry this operation posted; ``None`` when it was refused.
    journal_entry_id: UUID | None
    #: Why the ledger refused the operation; ``None`` when it posted.
    detail: str | None
    #: ``True`` when the outcome is one recorded by an earlier request.
    replayed: bool


def to_operation_result(result: PostingResult) -> OperationResultRead:
    return OperationResultRead(
        operation_id=str(result.operation_id),
        result=result.verdict,
        journal_entry_id=result.journal_entry_id,
        detail=result.detail,
        replayed=result.replayed,
    )
