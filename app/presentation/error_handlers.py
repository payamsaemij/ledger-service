"""Application errors to HTTP responses, in one place.

Every response keeps FastAPI's ``{"detail": ...}`` shape. Only errors the
ledger's own use cases raise are translated here, each with its own
meaningful status — database internals never reach an API client.
"""

from collections.abc import Callable

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.application.ledger.exceptions import InvalidStatementCursorError
from app.domain.ledger import (
    AccountNotProvisionedError,
    EntryAlreadyReversedError,
    JournalError,
    OperationRequestMismatchError,
    ReservationNotActiveError,
    ReservationNotFoundError,
    UnknownOperationError,
)

#: (error class, HTTP status). A lookup walks the error's class hierarchy, so
#: a specific class wins over the general one at the end.
_MAPPINGS: tuple[tuple[type[Exception], int], ...] = (
    # What was asked about does not exist.
    (AccountNotProvisionedError, status.HTTP_404_NOT_FOUND),
    (ReservationNotFoundError, status.HTTP_404_NOT_FOUND),
    (UnknownOperationError, status.HTTP_404_NOT_FOUND),
    # It exists, but this request can no longer be applied to it.
    (ReservationNotActiveError, status.HTTP_409_CONFLICT),
    (OperationRequestMismatchError, status.HTTP_409_CONFLICT),
    (EntryAlreadyReversedError, status.HTTP_409_CONFLICT),
    # A cursor this service never issued (an application-layer error).
    (InvalidStatementCursorError, status.HTTP_422_UNPROCESSABLE_CONTENT),
    # Any other rule the ledger enforces — a well-formed request it refuses:
    # a hold beyond the available balance, a
    # capture entry that does not balance or takes more than was held, an
    # account that would fall below its floor, ...
    (JournalError, status.HTTP_422_UNPROCESSABLE_CONTENT),
)


def _handler_for(status_code: int) -> Callable[[Request, Exception], JSONResponse]:
    def handler(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=status_code, content={"detail": str(exc)})

    return handler


def register_exception_handlers(app: FastAPI) -> None:
    """Map the ledger's errors to status codes."""
    for error, status_code in _MAPPINGS:
        app.add_exception_handler(error, _handler_for(status_code))
