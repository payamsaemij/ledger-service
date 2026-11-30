"""The request-id middleware: one id per call, echoed or minted, and one log line per request (CONTRACT-D D1)."""

import logging
import re
import time
from uuid import uuid4

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.infrastructure.http.correlation import request_id_var

logger = logging.getLogger(__name__)

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9@._-]{8,128}$")

#: Asked every few seconds by the platform's health checks, at the root and
#: under the API prefix. A probe that passes says nothing; one that fails is
#: logged like any other failure.
_PROBES = ("/health/live", "/health/ready")


def route_of(request: Request) -> str:
    """How a request is named in the logs: the route it took, as the service declares it.

    ``/api/v1/accounts/{account_reference}/statement``, never the path as it was
    sent — that names an account, and a statement's cursor. The framework
    records the route without the prefix of the routers above it, so the
    prefix is taken from where the route was matched on the path. A request
    that matched no route has only its path to go by.
    """
    declared = getattr(request.scope.get("route"), "path", None)
    if declared is None:
        return request.url.path
    sent = request.url.path.split("/")[1:]  # "/a/b" -> ["a", "b"]
    pattern = declared.split("/")[1:]
    if len(sent) < len(pattern):
        return declared
    # The route matched the end of the path; what lies before that is the prefix.
    tail, prefix = sent[-len(pattern) :], sent[: -len(pattern)]
    if all(
        word.startswith("{") or word == concrete
        for word, concrete in zip(pattern, tail, strict=True)
    ):
        return "/" + "/".join([*prefix, *pattern])
    return declared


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
