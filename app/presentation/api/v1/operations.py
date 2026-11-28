"""The operations API: posting the bank's operations, asking what became of one, and correcting one.

Internal service API: every endpoint requires the shared service token
(see ``app.presentation.deps.require_service_token``).

Answers are verdicts, not just status codes: a caller maps the ``result``
of the body and never has to parse a message. A ``200`` carries every
outcome the ledger DECIDED — posted, already recorded (``DUPLICATE``), or
refused by the state of an account — because only an answer that reached
the caller says what happened. An answer that never arrived is an unknown
outcome, and the caller resolves it by asking for the operation
(``GET /operations/{operation_id}``) or by sending the same request again:
the outcome of an operation id is recorded once and answered ever after.

Which accounts an operation moves is the ledger's own rule (see
``app.domain.ledger.journal.booking``): a request says what happened and
how much, never which lines to post.

Status codes: ``401`` no or wrong token; ``404`` nothing is recorded under
the operation id in the path; ``409`` the entry is already reversed — this
API keeps ``409`` for that one meaning, "already done", because its
callers read every ``409`` as a duplicate; ``422`` a well-formed request
the ledger refuses, an operation id reused for another request included.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import assert_never

from fastapi import APIRouter, Depends, HTTPException, status

from app.application.ledger.commands.post_adjustment import (
    PostAdjustmentCommand,
    PostAdjustmentHandler,
)
from app.application.ledger.commands.post_operation import (
    PostOperationCommand,
    PostOperationHandler,
)
from app.application.ledger.commands.reverse_entry import ReverseEntryCommand, ReverseEntryHandler
from app.application.ledger.ports import UnitOfWork
from app.application.ledger.queries.get_operation import GetOperationHandler
from app.domain.ledger import (
    Currency,
    ExternalTransferPosting,
    LoanDisbursementPosting,
    LoanRepaymentPosting,
    Money,
    OperationId,
    OperationRequestMismatchError,
    Posting,
    TransferPosting,
)
from app.presentation.deps import (
    get_uow,
    parse_account_reference,
    parse_journal_line,
    parse_operation_id,
    require_service_token,
)
from app.presentation.schemas.operation import (
    ExternalTransferRequest,
    LoanDisbursementRequest,
    LoanRepaymentRequest,
    OperationAdjustRequest,
    OperationPostRequest,
    OperationResultRead,
    OperationReverseRequest,
    TransferRequest,
    to_operation_result,
)

router = APIRouter(
    prefix="/operations",
    tags=["operations"],
    dependencies=[Depends(require_service_token)],
)


@router.post("", response_model=OperationResultRead, status_code=status.HTTP_200_OK)
def post_operation(
    payload: OperationPostRequest,
    uow: UnitOfWork = Depends(get_uow),
) -> OperationResultRead:
    """Post one of the bank's operations under your own operation id.

    A transfer, a transfer out through a payment rail, a loan paid out or a
    loan paid back — told apart by ``type``. ``200`` with the outcome,
    whatever it is: ``POSTED`` with the entry, ``DUPLICATE`` when the
    operation id was recorded already (the body is that recorded outcome),
    or a refusal with its reason. Send this again after any answer you did
    not receive: an operation posts at most once under its id.
    """
    with _a_reused_operation_id_is_a_refusal():
        result = PostOperationHandler(uow).handle(
            PostOperationCommand(OperationId(payload.operation_id), _posting(payload))
        )
    return to_operation_result(result)


@router.get("/{operation_id}", response_model=OperationResultRead)
def get_operation(
    operation_id: str,
    uow: UnitOfWork = Depends(get_uow),
) -> OperationResultRead:
    """What the ledger recorded under an operation id — how an unknown outcome is resolved.

    ``200`` with the outcome when the operation is recorded: ``DUPLICATE``
    and the entry if it was posted (the word a repeated request gets, for
    the same reason — it was posted already), or the refusal and its
    reason. ``404`` when nothing is recorded: nothing was posted under this
    id. Asking changes nothing, and says nothing about a request of yours
    that is still on its way: resolve that by sending it again.
    """
    outcome = GetOperationHandler(uow).handle(parse_operation_id(operation_id))
    return to_operation_result(outcome)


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
    with _a_reused_operation_id_is_a_refusal():
        result = ReverseEntryHandler(uow).handle(
            ReverseEntryCommand(
                operation_id=OperationId(payload.operation_id),
                target_operation_id=parse_operation_id(operation_id),
                reason=payload.reason,
                requested_by=payload.requested_by,
            )
        )
    return to_operation_result(result)


@router.post("/{operation_id}/adjust", response_model=OperationResultRead)
def adjust_operation(
    operation_id: str,
    payload: OperationAdjustRequest,
    uow: UnitOfWork = Depends(get_uow),
) -> OperationResultRead:
    """Correct part of the entry posted under ``operation_id`` with a new entry.

    The lines are the caller's — a fee given back, a shortfall completed —
    on the accounts of that entry only. Like a reversal, an adjustment
    says why it was made and who asked for it.
    """
    with _a_reused_operation_id_is_a_refusal():
        result = PostAdjustmentHandler(uow).handle(
            PostAdjustmentCommand(
                operation_id=OperationId(payload.operation_id),
                adjusts_operation_id=parse_operation_id(operation_id),
                lines=tuple(parse_journal_line(request) for request in payload.lines),
                reason=payload.reason,
                requested_by=payload.requested_by,
            )
        )
    return to_operation_result(result)


@contextmanager
def _a_reused_operation_id_is_a_refusal() -> Iterator[None]:
    """A used operation id sent with another request is refused with ``422``.

    Not ``409``, which this API keeps for "already done" (see the module):
    a reused id is anything but a duplicate, and a caller that read it as
    one would believe a request posted that never did.
    """
    try:
        yield
    except OperationRequestMismatchError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
        ) from error


def _posting(payload: OperationPostRequest) -> Posting:
    """The request as the domain's description of the operation.

    What happened and how much — never which lines to post: that is the
    booking rule's. Where a request names a customer's account it must be
    one, and the booking refuses one of the ledger's own accounts there.
    """
    match payload:
        case TransferRequest():
            return TransferPosting(
                parse_account_reference(payload.source_account_reference),
                parse_account_reference(payload.destination_account_reference),
                _rials(payload.amount),
                _rials(payload.fee),
            )
        case ExternalTransferRequest():
            return ExternalTransferPosting(
                parse_account_reference(payload.source_account_reference),
                _rials(payload.amount),
                _rials(payload.fee),
            )
        case LoanDisbursementRequest():
            return LoanDisbursementPosting(
                parse_account_reference(payload.account_reference), _rials(payload.amount)
            )
        case LoanRepaymentRequest():
            return LoanRepaymentPosting(
                parse_account_reference(payload.account_reference),
                _rials(payload.amount),
                _rials(payload.interest),
            )
        case _:
            assert_never(payload)


def _rials(amount: int) -> Money:
    return Money(amount, Currency.IRR)
