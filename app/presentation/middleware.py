"""The request-id middleware: one id per call, echoed or minted (CONTRACT-D D1)."""

import re
from uuid import uuid4

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.infrastructure.http.correlation import request_id_var

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9@._-]{8,128}$")


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Echo a well-formed incoming X-Request-ID or mint a new one.

    The id lands in the request-id contextvar (so future outbound adapters
    forward it, CONTRACT-D D1) and is returned to the caller for tracing.
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        incoming = request.headers.get("x-request-id", "")
        request_id = incoming if _REQUEST_ID_PATTERN.fullmatch(incoming) else uuid4().hex
        request.state.request_id = request_id
        request_id_var.set(request_id)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response
