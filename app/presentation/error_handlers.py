"""Application errors to HTTP responses, in one place.

Every response keeps FastAPI's ``{"detail": ...}`` shape. Only errors the
ledger's own use cases raise are translated here, each with its own
meaningful status — database internals never reach an API client. What no
use case raised ends here as well: a database the ledger could not reach
is a ``503``, and anything else is a ``500`` that says nothing about what
went wrong. The caller quotes the request id; the log has the rest.
"""

import logging
from collections.abc import Callable

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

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
from app.presentation.middleware import route_of

logger = logging.getLogger(__name__)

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

#: A connection the ledger could not get, waited too long for, or lost —
#: and a statement the database gave up on (its time, or a lock's, ran out:
#: psycopg raises those as ``OperationalError`` too). The transaction did not
#: complete, so nothing such a request did has lasted: a caller may send it
#: again under the same operation id. ``TimeoutError`` is the pool's: every
#: connection is out.
_CONNECTION_LOST = (InterfaceError, OperationalError, PoolTimeoutError)

_DATABASE_AWAY = "the ledger's database is not answering; try again later"
_INTERNAL_ERROR = "internal server error"


def _handler_for(status_code: int) -> Callable[[Request, Exception], JSONResponse]:
    def handler(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=status_code, content={"detail": str(exc)})

    return handler


def _failed(request: Request, status_code: int, detail: str) -> JSONResponse:
    """A failure of the service itself: the shape of every other error, and its request id.

    The id is what the caller quotes; a request that failed inside the
    service may never have reached the point where it is returned normally.
    """
    response = JSONResponse(status_code=status_code, content={"detail": detail})
    response.headers["X-Request-ID"] = request.state.request_id
    return response


def _database_is_away(request: Request, error: Exception) -> JSONResponse:
    """``503``: the request was fine; the ledger's database was not.

    What the database said is logged — why a connection was refused names
    no row and no secret — and the caller is told only to try again.
    """
    logger.warning(
        "%s %s -> 503 (request-id=%s): the database is away (%s)",
        request.method,
        route_of(request),
        request.state.request_id,
        getattr(error, "orig", error),
    )
    return _failed(request, status.HTTP_503_SERVICE_UNAVAILABLE, _DATABASE_AWAY)


def _unhandled(request: Request, error: Exception) -> JSONResponse:
    """``500``: a bug, or a database error that is not a lost connection.

    The caller learns that the request failed and nothing else. The
    exception goes on to the server after this, and the server logs it with
    its traceback; here only the fact is recorded, with the request id that
    finds it.
    """
    logger.error(
        "%s %s -> 500 (request-id=%s): unhandled %s",
        request.method,
        route_of(request),
        request.state.request_id,
        type(error).__name__,
    )
    return _failed(request, status.HTTP_500_INTERNAL_SERVER_ERROR, _INTERNAL_ERROR)


def register_exception_handlers(app: FastAPI) -> None:
    """Map the ledger's errors to status codes."""
    for error, status_code in _MAPPINGS:
        app.add_exception_handler(error, _handler_for(status_code))
    for error in _CONNECTION_LOST:
        app.add_exception_handler(error, _database_is_away)
    app.add_exception_handler(Exception, _unhandled)
