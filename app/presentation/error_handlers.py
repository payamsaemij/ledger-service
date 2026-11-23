"""Application errors to HTTP responses, in one place.

Every response keeps FastAPI's ``{"detail": ...}`` shape. Only errors the
ledger's own use cases raise are translated here, each with its own
meaningful status — database internals never reach an API client.
"""

from collections.abc import Callable

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.application.ledger.queries import InvalidStatementCursorError
from app.domain.ledger import AccountNotProvisionedError

#: (error class, HTTP status): an account that does not exist, and a cursor
#: this service never issued.
_MAPPINGS: tuple[tuple[type[Exception], int], ...] = (
    (AccountNotProvisionedError, status.HTTP_404_NOT_FOUND),
    (InvalidStatementCursorError, status.HTTP_422_UNPROCESSABLE_CONTENT),
)


def _handler_for(status_code: int) -> Callable[[Request, Exception], JSONResponse]:
    def handler(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=status_code, content={"detail": str(exc)})

    return handler


def register_exception_handlers(app: FastAPI) -> None:
    """Map the ledger's errors to status codes."""
    for error, status_code in _MAPPINGS:
        app.add_exception_handler(error, _handler_for(status_code))
