"""The middleware of the requests: the id each one is given, and where every one of them is counted, timed, logged and traced."""

import logging
import re
import time
from uuid import uuid4

from opentelemetry import trace
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.infrastructure.http.correlation import request_id_var
from app.infrastructure.instrumentation import (
    METRICS_PATH,
    UNMATCHED,
    Instrumentation,
    method_of,
    route_of,
)
from app.infrastructure.logging import REQUEST_ID, failure_written
from app.infrastructure.tracing import (
    ERROR_TYPE,
    METHOD,
    ROUTE,
    SCHEME,
    STATUS_CODE,
    Tracing,
    callers_span,
)

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9@._-]{8,128}$")


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Echo a well-formed incoming X-Request-ID or mint a new one.

    The id lands in the request-id contextvar (so future outbound adapters
    forward it, CONTRACT-D D1) and is returned to the caller for tracing.
    The request's line is written by ``RequestLoggingMiddleware``, once the
    request is over — answered or not.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        incoming = request.headers.get("x-request-id", "")
        request_id = incoming if _REQUEST_ID_PATTERN.fullmatch(incoming) else uuid4().hex
        request.state.request_id = request_id
        request_id_var.set(request_id)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response


logger = logging.getLogger(__name__)

#: What is asked every few seconds by the platform. A probe or a scrape that
#: passes says nothing; one that fails is logged like any other request.
PROBES = ("/health/live", "/health/ready")
_QUIET_WHEN_PASSED = (*PROBES, "/metrics")

#: Where a handler that answers for a failure leaves the error it answered
#: for: on the request's state, for the request's line to carry.
FAILURE = "failure"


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


class RequestLoggingMiddleware:
    """Write the one line a request leaves behind.

    Written against ASGI itself, like the counting middleware: it wraps
    nothing and changes nothing, only reads what passes. The line is written
    once the request is over — answered, or ended in an exception — because
    that is when the framework has recorded which route was matched.

    Nothing of the request as it was sent is in the line: no header, no body,
    no query string, and not its path. A request is named by its method and
    by the route the service declares, and one that matched no route is
    ``unmatched``. Its id is the one the request-id middleware gave it, which
    the caller was given in ``X-Request-ID``.

    A refusal is a warning — a caller whose secret or scope is wrong says so
    on every request it makes — and a failure is an error. A request that
    ends in an exception leaves its line here, with the exception and its
    traceback, once: the server does not write it a second time. An exception
    handler that answers for a failure instead — a ``503`` when the database
    is away — leaves the error on the request's state (``request.state.failure``),
    and the line carries it the same way.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        status: int | None = None

        async def answer(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        began = time.perf_counter()
        try:
            await self.app(scope, receive, answer)
        except Exception as error:
            failure_written(error)
            # What the server answers when nothing else did.
            _the_line(
                scope, status if status is not None else 500, time.perf_counter() - began, error
            )
            raise
        if status is not None:
            # Answered by the service — for a failure, when a handler left it on the request.
            state = scope.get("state") or {}
            _the_line(scope, status, time.perf_counter() - began, state.get(FAILURE))


def _the_line(scope: Scope, status: int, seconds: float, failure: Exception | None) -> None:
    """The request's line: its method, route, status, time and id — and the error, when there is one."""
    route = route_of(scope)
    if failure is None and status < 400 and route.endswith(_QUIET_WHEN_PASSED):
        return
    if failure is not None or status >= 500:
        level = logging.ERROR
    elif status >= 400:
        level = logging.WARNING
    else:
        level = logging.INFO
    fields: dict[str, object] = {
        "method": method_of(scope),
        "route": route,
        "status": status,
        "duration_ms": round(seconds * 1000),
    }
    request_id = (scope.get("state") or {}).get(REQUEST_ID)
    if request_id is not None:
        fields[REQUEST_ID] = request_id
    if failure is None:
        logger.log(level, "request answered", extra=fields)
    else:
        logger.log(level, "request failed", extra=fields, exc_info=failure)


class RequestTracingMiddleware:
    """Make one span of a request, open around all of its handling.

    Written against ASGI itself, like the counting and the logging middleware,
    and outermost of them all: the request's line is written inside the span,
    so that the line carries the trace's id and the span's. It wraps nothing
    and changes nothing, only reads what passes.

    Nothing of the request as it was sent is on the span — no header, no body,
    no query string, and not its path. A request is named by its method and by
    the route the service declares, as its line is, and one that matched no
    route is ``unmatched``. A probe and a scrape are not traced at all.

    Where the request comes with a ``traceparent`` — the one header of it that
    is read — the span is the child of the call that caused it, and its trace is
    the caller's. Where it comes with none, or with one not as W3C writes it, the
    span is the root of a trace of the service's own. A caller may join a request
    to its trace; it may not say whether the request's span is made.

    An exception puts its type on the span and never its message. A failure —
    an exception, or an answer of ``500`` or more — is a span in error.

    Where no endpoint was configured, no span is made and this changes nothing.
    """

    def __init__(self, app: ASGIApp, *, tracing: Tracing) -> None:
        self.app = app
        self.tracing = tracing

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        tracer = self.tracing.tracer
        if scope["type"] != "http" or tracer is None or _is_asked_often(scope["path"]):
            await self.app(scope, receive, send)
            return

        status: int | None = None

        async def answer(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        method = method_of(scope)
        span = tracer.start_span(
            method,
            context=callers_span(scope.get("headers", ())),
            kind=trace.SpanKind.SERVER,
            attributes={METHOD: method, SCHEME: scope.get("scheme", "http")},
            record_exception=False,
            set_status_on_exception=False,
        )
        failure: Exception | None = None
        # The span is the current one for all that follows: the request's line
        # is written inside it, and each statement's span is made under it.
        with trace.use_span(span, end_on_exit=False):
            try:
                await self.app(scope, receive, answer)
            except Exception as error:
                failure = error
                raise
            finally:
                _the_span_is_closed(span, scope, method, status, failure)


def _is_asked_often(path: str) -> bool:
    """Whether a path is a probe's or a scrape's — what is not traced, as it says nothing in the log.

    Read before the request is routed, so by its last words alone: the ledger's
    probes are asked at the root and under ``/api/v1``, and its metrics are
    scraped at both.
    """
    return path.endswith(_QUIET_WHEN_PASSED)


def _the_span_is_closed(
    span: trace.Span, scope: Scope, method: str, status: int | None, failure: Exception | None
) -> None:
    """End the request's span, once the framework has recorded which route was matched."""
    route = route_of(scope)
    span.update_name(f"{method} {route}")
    if route != UNMATCHED:
        span.set_attribute(ROUTE, route)
    if status is not None:
        span.set_attribute(STATUS_CODE, status)
    if failure is None:
        # Answered for a failure by a handler, which left the error on the request.
        failure = (scope.get("state") or {}).get(FAILURE)
    if failure is not None or (status is not None and status >= 500):
        span.set_attribute(
            ERROR_TYPE, type(failure).__name__ if failure is not None else str(status)
        )
        span.set_status(trace.StatusCode.ERROR)
    span.end()
