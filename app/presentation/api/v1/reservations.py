"""The reservation API: placing a hold, reading it, capturing it, releasing it.

Internal service API: reading a hold takes ``reservations:read``, and
placing, capturing or releasing one takes ``reservations:write``
(see ``app.presentation.deps.require``).

A hold is not money movement. Money moves only in a capture, as the one
balanced journal entry the caller sends with it. Expiry needs no endpoint:
the ledger ends lapsed holds itself (the sweep, and every write on the
account); a caller that asks about a lapsed hold is told it EXPIRED.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, Response, status

from app.application.ledger.commands.capture_reservation import (
    CaptureReservationCommand,
    CaptureReservationHandler,
)
from app.application.ledger.commands.release_reservation import ReleaseReservationHandler
from app.application.ledger.commands.reserve_funds import ReserveFundsCommand, ReserveFundsHandler
from app.application.ledger.ports import PostingMetrics, UnitOfWork
from app.application.ledger.posting import PostingVerdict
from app.application.ledger.queries.get_reservation import GetReservationHandler
from app.domain.ledger import AccountReference, Money, OperationId
from app.domain.ledger.value_objects.currency import Currency
from app.presentation.deps import (
    ACCESS_REFUSALS,
    Scope,
    authenticate_service,
    get_posting_metrics,
    get_uow,
    parse_journal_line,
    require,
)
from app.presentation.schemas.reservation import (
    CaptureRead,
    ReservationCaptureRequest,
    ReservationCreateRequest,
    ReservationRead,
    ReservationReleaseRequest,
    to_reservation_read,
)

router = APIRouter(
    prefix="/reservations",
    tags=["reservations"],
    responses=ACCESS_REFUSALS,
    dependencies=[Depends(authenticate_service)],
)


@router.post(
    "",
    response_model=ReservationRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require(Scope.RESERVATIONS_WRITE))],
)
def place_reservation(
    payload: ReservationCreateRequest,
    response: Response,
    uow: UnitOfWork = Depends(get_uow),
) -> ReservationRead:
    """Hold ``amount`` of the account until ``expires_at``.

    ``201`` for a new hold. A request repeated with the same
    ``operation_id`` answers ``200`` with the hold it placed, whatever
    state that hold is in now.
    """
    result = ReserveFundsHandler(uow).handle(
        ReserveFundsCommand(
            operation_id=OperationId(payload.operation_id),
            account=AccountReference(payload.account_reference),
            amount=Money(payload.amount, Currency.IRR),
            expires_at=payload.expires_at,
            reason=payload.reason,
            reference=payload.reference,
        )
    )
    if result.replayed:
        response.status_code = status.HTTP_200_OK
    return to_reservation_read(result.reservation)


@router.get(
    "/{reservation_id}",
    response_model=ReservationRead,
    dependencies=[Depends(require(Scope.RESERVATIONS_READ))],
)
def get_reservation(
    reservation_id: UUID,
    uow: UnitOfWork = Depends(get_uow),
) -> ReservationRead:
    """One reservation and, if it ended, how."""
    return to_reservation_read(GetReservationHandler(uow).handle(reservation_id))


@router.post(
    "/{reservation_id}/capture",
    response_model=CaptureRead,
    dependencies=[Depends(require(Scope.RESERVATIONS_WRITE))],
)
def capture_reservation(
    reservation_id: UUID,
    payload: ReservationCaptureRequest,
    response: Response,
    uow: UnitOfWork = Depends(get_uow),
    metrics: PostingMetrics = Depends(get_posting_metrics),
) -> CaptureRead:
    """Take held funds by posting one balanced journal entry.

    ``201`` when the entry was posted. A capture repeated for the same
    reservation answers ``200`` with the first capture's outcome and posts
    nothing again.
    """
    lines = tuple(parse_journal_line(request) for request in payload.lines)
    result = CaptureReservationHandler(uow, metrics=metrics).handle(
        CaptureReservationCommand(reservation_id, lines)
    )
    response.status_code = (
        status.HTTP_200_OK
        if result.verdict is PostingVerdict.DUPLICATE
        else status.HTTP_201_CREATED
    )
    return CaptureRead(
        verdict=result.verdict,
        replayed=result.replayed,
        reservation=to_reservation_read(result.reservation),
    )


@router.post(
    "/{reservation_id}/release",
    response_model=ReservationRead,
    dependencies=[Depends(require(Scope.RESERVATIONS_WRITE))],
)
def release_reservation(
    reservation_id: UUID,
    payload: ReservationReleaseRequest,
    uow: UnitOfWork = Depends(get_uow),
) -> ReservationRead:
    """Lift the hold; nothing moves. Releasing a released hold answers again."""
    result = ReleaseReservationHandler(uow).handle(
        reservation_id, reason=payload.reason
    )
    return to_reservation_read(result.reservation)
