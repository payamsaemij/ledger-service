"""The operations API: what the ledger answers for an operation, and undoing one.

Internal service API: every endpoint requires the shared service token
(see ``app.presentation.deps.require_service_token``).

Answers are verdicts, not just status codes: a caller maps the ``result``
of the body and never has to parse a message. A ``200`` carries every
outcome the ledger DECIDED — posted, already recorded (``DUPLICATE``), or
refused by the state of an account — because only an answer that reached
the caller says what happened; anything else is an unknown outcome, which
the caller resolves by asking again under the same operation id.

Status codes: ``401`` no or wrong token; ``404`` nothing was posted under
the operation in the path; ``409`` the entry is already reversed — this
API keeps ``409`` for that one meaning, "already done", because its
callers read every ``409`` as a duplicate; ``422`` a well-formed request
the ledger refuses.
"""

from fastapi import APIRouter, Depends, HTTPException, status

from app.application.ledger.commands.reverse_entry import ReverseEntryCommand, ReverseEntryHandler
from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import OperationId, OperationRequestMismatchError
from app.presentation.deps import get_uow, parse_operation_id, require_service_token
from app.presentation.schemas.operation import (
    OperationResultRead,
    OperationReverseRequest,
    to_operation_result,
)

router = APIRouter(
    prefix="/operations",
    tags=["operations"],
    dependencies=[Depends(require_service_token)],
)


@router.post("/{operation_id}/reverse", response_model=OperationResultRead)
def reverse_operation(
    operation_id: str,
    payload: OperationReverseRequest,
    uow: UnitOfWork = Depends(get_uow),
) -> OperationResultRead:
    """Undo, in full, the entry posted under ``operation_id``.

    The reversal is a new entry that mirrors the original on every line;
    the original is never touched. A request repeated with the same
    ``operation_id`` answers ``DUPLICATE`` with the outcome the first one
    recorded, and an entry is reversed at most once.
    """
    try:
        result = ReverseEntryHandler(uow).handle(
            ReverseEntryCommand(
                operation_id=OperationId(payload.operation_id),
                target_operation_id=parse_operation_id(operation_id),
                reason=payload.reason,
                requested_by=payload.requested_by,
            )
        )
    except OperationRequestMismatchError as error:
        # Not 409, which this API keeps for "already done" (see the module):
        # an operation id reused for another request is a refusal.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
        ) from error
    return to_operation_result(result)
