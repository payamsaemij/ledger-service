"""The request-id middleware: one id per call, echoed or minted, and one log line per request (CONTRACT-D D1)."""

import logging
import re
import time
from uuid import uuid4

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.infrastructure.http.correlation import request_id_var
from app.infrastructure.instrumentation import (
    METRICS_PATH,
    UNMATCHED,
    Instrumentation,
)
from app.infrastructure.instrumentation import (
    route_of as route_as_declared,
)

logger = logging.getLogger(__name__)

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9@._-]{8,128}$")

#: Asked every few seconds by the platform's health checks, at the root and
#: under the API prefix. A probe that passes says nothing; one that fails is
#: logged like any other failure.
_PROBES = ("/health/live", "/health/ready")


def route_of(request: Request) -> str:
    """How a request is named in the logs: the route it took, as the service declares it.

    ``/api/v1/accounts/{account_reference}/statement``, never the path as it was
    sent — that names an account, and a statement's cursor.

    The rule is the instrumentation's, which the metrics follow too
    (``app.infrastructure.instrumentation.route_of``). They differ in one
    case: a request that matched no route keeps its path here, where a line of
    log harms nothing, and is ``unmatched`` in the metrics, where the values of
    a label must be known in advance.
    """
    named = route_as_declared(request.scope)
    return request.url.path if named == UNMATCHED else named


def report(request: Request, status_code: int, seconds: float, request_id: str) -> None:
    """The one line a request leaves behind: its route, its status, how long it took, its id.

    Nothing of the request itself is in it: no header, no body. A refusal
    is a warning — a caller whose secret or scope is wrong says so on every
    request it makes — and a failure of the service is an error.
    """
    route = route_of(request)
    if status_code < 400 and route.endswith(_PROBES):
        return
    if status_code >= 500:
        level = logging.ERROR
    elif status_code >= 400:
        level = logging.WARNING
    else:
        level = logging.INFO
    logger.log(
        level,
        "%s %s -> %d in %.0fms (request-id=%s)",
        request.method,
        route,
        status_code,
        seconds * 1000,
        request_id,
    )


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Echo a well-formed incoming X-Request-ID or mint a new one; log the request.

    The id lands in the request-id contextvar (so future outbound adapters
    forward it, CONTRACT-D D1) and is returned to the caller for tracing.
    The request is logged once it is answered; a request that ends in an
    exception is not answered here, and what handles that logs it.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        incoming = request.headers.get("x-request-id", "")
        request_id = incoming if _REQUEST_ID_PATTERN.fullmatch(incoming) else uuid4().hex
        request.state.request_id = request_id
        request_id_var.set(request_id)
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        report(request, response.status_code, time.perf_counter() - started, request_id)
        return response


class RequestMetricsMiddleware:
    """Count and time each request, by its method, its route and the class of its status.

    Written against ASGI itself rather than with ``BaseHTTPMiddleware``: it
    wraps nothing and copies nothing, only reads what passes. The route is
    read from the scope once the request is over, because that is when the
    framework has recorded which route was matched.

    A request that raises before it is answered is a failure of the service,
    is counted as ``5xx``, and its exception goes on to whoever answers it. One
    that ends with neither an answer nor a failure — cancelled — is not
    counted: it neither succeeded nor failed. A scrape of ``/metrics`` passes
    through uncounted; the ledger's own metrics under ``/api/v1`` are counted
    like any other request, being asked with a token.
    """

    def __init__(self, app: ASGIApp, instrumentation: Instrumentation) -> None:
        self.app = app
        self.instrumentation = instrumentation

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") == METRICS_PATH:
            await self.app(scope, receive, send)
            return

        status: int | None = None

        async def answer(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        began = time.perf_counter()
        self.instrumentation.request_entered()
        try:
            await self.app(scope, receive, answer)
        except Exception:
            if status is None:
                status = 500  # it raised before it answered
            raise
        finally:
            self.instrumentation.request_left(scope, status, time.perf_counter() - began)
