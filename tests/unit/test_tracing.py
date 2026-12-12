"""The spans, held to the traces standard. The same file is in every service.

Nothing of the platform is needed. A span is read from one kept in memory;
what a service sends is read from a Collector of the test's own; a request is
made to an application the size of a test; the database is SQLite in a file
of the test's.

A context is read from the headers a request comes with, sent in the headers
of a call, kept with an event, sent in the header of the record that carries
it and read from that record — in ``traceparent`` alone, as W3C Trace Context
writes it — and a call, the publishing of a record and a message are a span
each, as the traces standard says.
"""

import ast
import contextvars
import io
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient
from opentelemetry import trace
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.exc import IntegrityError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from app.infrastructure import tracing as the_tracing
from app.infrastructure.logging import (
    REQUEST_ID,
    SPAN_ID,
    TRACE_ID,
    span_open,
    the_log_handler,
)
from app.infrastructure.tracing import (
    ENVIRONMENT,
    ERROR_TYPE,
    MESSAGING_DESTINATION,
    MESSAGING_OPERATION,
    MESSAGING_SYSTEM,
    METHOD,
    NAME,
    NAMESPACE,
    NO_CALL,
    OPERATION,
    PEER_SERVICE,
    ROUTE,
    SCHEME,
    STATUS_CODE,
    SYSTEM,
    VERSION,
    Tracing,
    a_call,
    handling,
    operation_of,
    publishing,
    record_headers,
    trace_parent_in,
    trace_parent_of_the_span_open,
)
from app.presentation.middleware import RequestLoggingMiddleware, RequestTracingMiddleware
from tests.support.logging import assert_all_beside_the_standard, one_line
from tests.support.tracing import (
    CLIENT,
    CONSUMER,
    ERROR,
    INTERNAL,
    ON_THE_RESOURCE,
    PRODUCER,
    SERVER,
    SERVICE,
    UNSET,
    Kept,
    a_collector,
    as_sent,
    assert_beside_the_standard,
    the_span,
)

ROOT = Path(__file__).resolve().parents[2]
OWN = "app.tracing-test"

#: What a request carries that no span may: an account's number in its path,
#: and a phone number in its query.
AN_ACCOUNT = "9876500001234"
A_PHONE = "09120000000"

current: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)


class Away(Exception):
    """What a lost database raises, as a handler of the service sees it."""


class WithRequestId(BaseHTTPMiddleware):
    """What each service does around its requests: an id on the request's state and on the context."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = request.headers.get("x-request-id") or uuid4().hex
        request.state.request_id = request_id
        token = current.set(request_id)
        try:
            response = await call_next(request)
        finally:
            current.reset(token)
        return response


def answered_for(request: Request, error: Exception) -> JSONResponse:
    """What a handler does when it answers for a failure: leaves the error for the request's line."""
    request.state.failure = error
    return JSONResponse({"detail": "try again later"}, status_code=503)


def an_application(tracing: Tracing) -> FastAPI:
    """An application the size of a test, with the middleware the service runs, in their order."""
    application = FastAPI()
    application.add_middleware(WithRequestId)
    application.add_middleware(RequestLoggingMiddleware)
    application.add_middleware(RequestTracingMiddleware, tracing=tracing)
    inner = APIRouter(prefix="/api/v1")

    @inner.get("/accounts/{account_id}")
    def an_account(account_id: str) -> dict[str, str]:
        logging.getLogger(OWN).info("an account was read", extra={"kept": True})
        return {"account_id": account_id}

    @inner.get("/health/live")
    def alive() -> dict[str, str]:
        return {"status": "alive"}

    @inner.get("/health/ready")
    def not_ready() -> JSONResponse:
        return JSONResponse({"status": "unavailable"}, status_code=503)

    @inner.get("/metrics")
    def scraped_under_the_prefix() -> dict[str, bool]:
        return {"scraped": True}

    @inner.get("/unavailable")
    def unavailable() -> JSONResponse:
        return JSONResponse({"detail": "try again later"}, status_code=503)

    @inner.get("/refused")
    def refused() -> dict[str, str]:
        raise HTTPException(status_code=409, detail="refused")

    @inner.get("/away")
    def away() -> dict[str, str]:
        raise Away("the database is away")

    @inner.get("/broken")
    def broken() -> dict[str, str]:
        raise RuntimeError(f"a bug, on the account {AN_ACCOUNT}")

    @application.get("/metrics")
    def scraped() -> dict[str, bool]:
        return {"scraped": True}

    @application.get("/health/live")
    def root_alive() -> dict[str, str]:
        return {"status": "alive"}

    application.include_router(inner)
    application.add_exception_handler(Away, answered_for)
    return application


@contextmanager
def served(
    tracing: Tracing, *, hearing: bool = False
) -> Iterator[tuple[TestClient, io.StringIO | None]]:
    """The application under the test client, with the service's handler on the root logger when asked."""
    sink = io.StringIO() if hearing else None
    handler = the_log_handler(SERVICE, request_id=current.get, stream=sink) if hearing else None
    own = logging.getLogger("app")
    level = own.level
    if handler is not None:
        own.setLevel(logging.INFO)
        logging.getLogger().addHandler(handler)
    try:
        yield TestClient(an_application(tracing), raise_server_exceptions=False), sink
    finally:
        if handler is not None:
            logging.getLogger().removeHandler(handler)
            own.setLevel(level)
            handler.close()


def a_database(where: Path) -> Engine:
    engine = create_engine(f"sqlite:///{where / 'ledger.db'}")
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE accounts (number TEXT PRIMARY KEY, balance INTEGER NOT NULL)")
        )
    return engine


def write(engine: Engine, number: str = AN_ACCOUNT, balance: Any = 100) -> None:
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO accounts (number, balance) VALUES (:number, :balance)"),
            {"number": number, "balance": balance},
        )


# --- what is made, and where it goes ---


def test_where_no_endpoint_is_given_no_span_is_made_and_nothing_is_listened_to() -> None:
    tracing = Tracing(SERVICE, endpoint=None, version="1.0", environment="test")
    engine = create_engine("sqlite://")

    tracing.watch_database(engine)
    tracing.stop()

    assert (tracing.provider, tracing.tracer) == (None, None)
    assert not event.contains(engine, "before_cursor_execute", tracing._statement_began)


def test_the_resource_says_whose_spans_they_are() -> None:
    tracing = Tracing(
        SERVICE, endpoint="http://127.0.0.1:4318", version="1.2.3", environment="development"
    )
    try:
        said = dict(tracing.provider.resource.attributes)
        assert set(said) == ON_THE_RESOURCE
        assert (said[NAME], said[VERSION], said[ENVIRONMENT]) == (SERVICE, "1.2.3", "development")
    finally:
        tracing.stop()


def test_spans_go_to_the_endpoint_over_otlp_http_and_what_is_left_is_sent_at_a_stop() -> None:
    with a_collector() as collector:
        tracing = Tracing(SERVICE, endpoint=f"{collector.url}/", version="1.2.3", environment="test")
        with tracing.tracer.start_as_current_span("one"):
            pass
        tracing.stop()

    sent = as_sent(collector)
    assert [(span["service"], span["name"], span["kind"]) for span in sent] == [
        (SERVICE, "one", INTERNAL)
    ]


def test_the_off_switch_of_the_sdk_itself_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    tracing = Tracing(SERVICE, endpoint="http://127.0.0.1:4318", version="1.0", environment="test")
    with tracing.tracer.start_as_current_span("not made"):
        assert trace.get_current_span().get_span_context().is_valid is False
    tracing.stop()


@pytest.mark.parametrize(
    ("statement", "named"),
    [
        ("SELECT number FROM accounts", "SELECT"),
        ("  insert INTO accounts (number) VALUES (?)", "INSERT"),
        ("UPDATE accounts SET balance = 0", "UPDATE"),
        ("DELETE FROM accounts", "DELETE"),
        ("WITH empty AS (SELECT 1) SELECT * FROM empty", "STATEMENT"),
        ("", "STATEMENT"),
        (b"\x00\x01", "STATEMENT"),
        (None, "STATEMENT"),
    ],
)
def test_the_first_word_of_a_statement_names_its_span_and_no_other_word_does(
    statement: object, named: str
) -> None:
    assert operation_of(statement) == named


# --- a statement ---


def test_a_statement_inside_a_span_is_a_span_of_its_own_under_it(tmp_path: Path) -> None:
    kept, engine = Kept(), a_database(tmp_path)
    kept.tracing.watch_database(engine)
    with kept.tracing.tracer.start_as_current_span("a request"):
        write(engine)

    assert sorted(span["name"] for span in kept.spans) == ["INSERT", "a request"]
    request, statement = the_span(kept.spans, "a request"), the_span(kept.spans, "INSERT")
    assert (request["kind"], statement["kind"]) == (INTERNAL, CLIENT)
    assert statement["attributes"] == {
        SYSTEM: "sqlite",
        OPERATION: "INSERT",
        NAMESPACE: str(tmp_path / "ledger.db"),
    }
    assert (statement["trace_id"], statement["parent_span_id"]) == (
        request["trace_id"],
        request["span_id"],
    )
    assert (statement["status"], statement["events"]) == (UNSET, 0)
    assert_beside_the_standard(kept.spans)
    assert AN_ACCOUNT not in json.dumps(kept.spans)


def test_a_statement_outside_every_span_has_none(tmp_path: Path) -> None:
    kept, engine = Kept(), a_database(tmp_path)
    kept.tracing.watch_database(engine)
    write(engine)
    assert kept.spans == []


def test_a_statement_that_fails_is_an_error_by_the_type_of_what_raised_and_never_by_its_message(
    tmp_path: Path,
) -> None:
    kept, engine = Kept(), a_database(tmp_path)
    kept.tracing.watch_database(engine)
    with kept.tracing.tracer.start_as_current_span("a request"):
        with pytest.raises(IntegrityError):
            write(engine, balance=None)

    statement = the_span(kept.spans, "INSERT")
    assert statement["attributes"][ERROR_TYPE] == "IntegrityError"
    assert (statement["status"], statement["description"], statement["events"]) == (ERROR, None, 0)
    assert_beside_the_standard(kept.spans)
    # What the driver would have said of it: the statement, its columns and what it was given.
    assert AN_ACCOUNT not in json.dumps(kept.spans)
    assert "balance" not in json.dumps(statement)
    assert "IntegrityError" not in json.dumps(the_span(kept.spans, "a request"))


def test_an_engine_is_watched_once(tmp_path: Path) -> None:
    kept, engine = Kept(), a_database(tmp_path)
    kept.tracing.watch_database(engine)
    kept.tracing.watch_database(engine)
    with kept.tracing.tracer.start_as_current_span("a request"):
        write(engine)
    assert sorted(span["name"] for span in kept.spans) == ["INSERT", "a request"]


def test_a_failure_of_the_tracing_itself_reaches_no_statement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    kept, engine = Kept(), a_database(tmp_path)
    kept.tracing.watch_database(engine)

    def broken(*_arguments: object) -> None:
        raise RuntimeError("the tracing broke")

    monkeypatch.setattr(the_tracing.trace, "set_span_in_context", broken)
    with kept.tracing.tracer.start_as_current_span("a request"), caplog.at_level(
        logging.ERROR, logger="app.infrastructure.tracing"
    ):
        write(engine)
        write(engine, number="9876500001235", balance=200)

    # Both statements were made, and the failure is one line.
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM accounts")).scalar_one() == 2
    assert [record.getMessage() for record in caplog.records] == [
        "the tracing failed; its spans may be incomplete"
    ]


# --- a request ---


def test_a_request_is_one_span_named_by_its_method_and_route_with_nothing_of_the_path() -> None:
    kept = Kept()
    with served(kept.tracing) as (client, _):
        answered = client.get(
            f"/api/v1/accounts/{AN_ACCOUNT}?phone={A_PHONE}", headers={"X-Request-ID": "id-0001"}
        )

    assert answered.status_code == 200
    (span,) = kept.spans
    assert (span["name"], span["kind"]) == ("GET /api/v1/accounts/{account_id}", SERVER)
    assert span["attributes"] == {
        METHOD: "GET",
        SCHEME: "http",
        ROUTE: "/api/v1/accounts/{account_id}",
        STATUS_CODE: 200,
    }
    assert (span["status"], span["description"], span["events"]) == (UNSET, None, 0)
    assert span["trace_id"] not in ("", "0" * 32) and span["parent_span_id"] == ""
    assert AN_ACCOUNT not in json.dumps(kept.spans)
    assert A_PHONE not in json.dumps(kept.spans)
    assert_beside_the_standard(kept.spans)


def test_a_request_that_matched_no_route_is_unmatched_and_its_path_is_not_on_the_span() -> None:
    kept = Kept()
    with served(kept.tracing) as (client, _):
        answered = client.get(f"/api/v1/nothing-here-{AN_ACCOUNT}")

    assert answered.status_code == 404
    (span,) = kept.spans
    assert span["name"] == "GET unmatched"
    assert span["attributes"] == {METHOD: "GET", SCHEME: "http", STATUS_CODE: 404}
    assert span["status"] == UNSET
    assert AN_ACCOUNT not in json.dumps(kept.spans)


def test_a_probe_and_a_scrape_are_not_traced_even_when_it_fails() -> None:
    kept = Kept()
    with served(kept.tracing) as (client, _):
        codes = [
            client.get(path).status_code
            for path in (
                "/health/live",
                "/api/v1/health/live",
                "/api/v1/health/ready",
                "/metrics",
                "/api/v1/metrics",
            )
        ]
    assert codes == [200, 200, 503, 200, 200]
    assert kept.spans == []


def test_an_exception_is_on_the_span_by_its_type_and_never_by_its_message() -> None:
    kept = Kept()
    with served(kept.tracing) as (client, _):
        answered = client.get("/api/v1/broken")

    assert answered.status_code == 500
    (span,) = kept.spans
    assert span["name"] == "GET /api/v1/broken"
    assert (span["status"], span["description"], span["events"]) == (ERROR, None, 0)
    assert span["attributes"][ERROR_TYPE] == "RuntimeError"
    # The 500 is the server's answer, written outside the service: no status is on the span.
    assert STATUS_CODE not in span["attributes"]
    assert AN_ACCOUNT not in json.dumps(kept.spans)
    assert "a bug" not in json.dumps(kept.spans)


def test_an_answer_of_500_or_more_is_an_error_by_its_status() -> None:
    kept = Kept()
    with served(kept.tracing) as (client, _):
        answered = client.get("/api/v1/unavailable")

    assert answered.status_code == 503
    (span,) = kept.spans
    assert span["attributes"] == {
        METHOD: "GET",
        SCHEME: "http",
        ROUTE: "/api/v1/unavailable",
        STATUS_CODE: 503,
        ERROR_TYPE: "503",
    }
    assert (span["status"], span["description"]) == (ERROR, None)


def test_a_failure_a_handler_answers_for_is_on_the_span_by_its_type() -> None:
    kept = Kept()
    with served(kept.tracing) as (client, _):
        answered = client.get("/api/v1/away")

    assert answered.status_code == 503
    (span,) = kept.spans
    assert span["attributes"][ERROR_TYPE] == "Away"
    assert (span["status"], span["description"]) == (ERROR, None)


def test_a_refusal_is_not_an_error() -> None:
    kept = Kept()
    with served(kept.tracing) as (client, _):
        answered = client.get("/api/v1/refused")

    assert answered.status_code == 409
    (span,) = kept.spans
    assert span["attributes"][STATUS_CODE] == 409
    assert (span["status"], ERROR_TYPE in span["attributes"]) == (UNSET, False)


def test_where_no_endpoint_is_configured_no_span_is_made_and_the_answer_is_unchanged() -> None:
    tracing = Tracing(SERVICE, endpoint=None, version="1.0", environment="test")
    with served(tracing) as (client, _):
        answered = client.get(f"/api/v1/accounts/{AN_ACCOUNT}")

    assert (answered.status_code, answered.json()) == (200, {"account_id": AN_ACCOUNT})
    assert tracing.tracer is None


def test_the_request_s_line_is_written_inside_its_span_and_carries_its_two_ids() -> None:
    kept = Kept()
    with served(kept.tracing, hearing=True) as (client, sink):
        client.get("/api/v1/accounts/abc", headers={"X-Request-ID": "id-0002"})

    assert sink is not None
    (span,) = kept.spans
    lines = assert_all_beside_the_standard(sink.getvalue(), SERVICE)
    line = one_line(lines, "request answered")
    assert (line[REQUEST_ID], line[TRACE_ID], line[SPAN_ID]) == (
        "id-0002",
        span["trace_id"],
        span["span_id"],
    )
    # What the handler wrote while serving the request carries the same three.
    logged = one_line(lines, "an account was read")
    assert (logged[TRACE_ID], logged[SPAN_ID]) == (span["trace_id"], span["span_id"])


# --- the context a request comes with ---


#: A context as a caller sends one — W3C Trace Context's ``traceparent``: a
#: version, the trace's id, the span of the call, and the trace's flags.
A_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
A_CALLERS_SPAN = "00f067aa0ba902b7"
THE_CALLER = f"00-{A_TRACE}-{A_CALLERS_SPAN}-01"

#: What is not one: no format of it, an id of zeroes, a version refused, or
#: longer than the longest one written.
NOT_AS_W3C_WRITES_ONE = [
    "junk",
    f"00-{A_TRACE}-{A_CALLERS_SPAN}-9",
    f"00-{A_TRACE}-{A_CALLERS_SPAN}",
    f"00-{'0' * 32}-{A_CALLERS_SPAN}-01",
    f"00-{A_TRACE}-{'0' * 16}-01",
    f"ff-{A_TRACE}-{A_CALLERS_SPAN}-01",
    f"00-{A_TRACE.upper()}-{A_CALLERS_SPAN}-01",
    f"01-{A_TRACE}-{A_CALLERS_SPAN}-01-extra",
    f"00-{A_TRACE}-{A_CALLERS_SPAN}-01" + "0" * 500,
]


def test_a_request_is_the_child_of_the_span_its_caller_names() -> None:
    kept = Kept()
    with served(kept.tracing) as (client, _):
        answered = client.get("/api/v1/accounts/abc", headers={"traceparent": THE_CALLER})

    assert answered.status_code == 200
    (span,) = kept.spans
    assert (span["name"], span["kind"]) == ("GET /api/v1/accounts/{account_id}", SERVER)
    assert (span["trace_id"], span["parent_span_id"]) == (A_TRACE, A_CALLERS_SPAN)
    # Nothing else of the request is on the span, as of one that came with no context.
    assert span["attributes"] == {
        METHOD: "GET",
        SCHEME: "http",
        ROUTE: "/api/v1/accounts/{account_id}",
        STATUS_CODE: 200,
    }
    assert_beside_the_standard(kept.spans)


@pytest.mark.parametrize("written", NOT_AS_W3C_WRITES_ONE)
def test_a_traceparent_not_as_w3c_writes_one_is_ignored_and_the_request_is_a_root(
    written: str,
) -> None:
    kept = Kept()
    with served(kept.tracing) as (client, _):
        answered = client.get("/api/v1/accounts/abc", headers={"traceparent": written})

    assert answered.status_code == 200
    (span,) = kept.spans
    assert (span["parent_span_id"], span["trace_id"] == A_TRACE) == ("", False)
    assert written not in json.dumps(kept.spans)


def test_tracestate_is_neither_read_nor_kept(
    caplog: pytest.LogCaptureFixture,
) -> None:
    state = "rojo=00f067aa0ba902b7,congo=t61rcWkgMzE"
    with a_collector() as collector:
        tracing = Tracing(SERVICE, endpoint=collector.url, version="1.2.3", environment="test")
        with served(tracing) as (client, _), caplog.at_level(
            logging.WARNING, logger="opentelemetry.trace.span"
        ):
            client.get(
                "/api/v1/accounts/abc", headers={"traceparent": THE_CALLER, "tracestate": state}
            )
        tracing.stop()

    # The SDK's own logger says nothing: asked for the state, it was answered nothing.
    assert caplog.records == []

    (span,) = as_sent(collector)
    assert (span["trace_id"], span["parent_span_id"]) == (A_TRACE, A_CALLERS_SPAN)
    assert span["trace_state"] == ""
    assert state not in json.dumps(as_sent(collector))


def test_a_caller_s_flag_never_decides_whether_a_span_is_made() -> None:
    """The caller said not to sample. The span is made all the same.

    A line names a trace, and the trace is where the lines say it is.
    """
    with a_collector() as collector:
        tracing = Tracing(SERVICE, endpoint=collector.url, version="1.2.3", environment="test")
        with served(tracing, hearing=True) as (client, sink):
            client.get(
                "/api/v1/accounts/abc",
                headers={"traceparent": f"00-{A_TRACE}-{A_CALLERS_SPAN}-00"},
            )
        tracing.stop()

    assert sink is not None
    sent = as_sent(collector)
    assert [(span["name"], span["trace_id"]) for span in sent] == [
        ("GET /api/v1/accounts/{account_id}", A_TRACE)
    ]
    line = one_line(assert_all_beside_the_standard(sink.getvalue(), SERVICE), "request answered")
    assert (line[TRACE_ID], line[SPAN_ID]) == (sent[0]["trace_id"], sent[0]["span_id"])


# --- a call ---


THE_ROUTE = "/api/v1/customers/{customer_ref}"
THE_PEER = "customer-service"


def test_a_call_is_one_span_under_the_span_open_and_its_context_travels_with_it() -> None:
    kept = Kept()
    with kept.tracing.tracer.start_as_current_span("a request"):
        call = a_call(kept.tracing, "get", THE_ROUTE, peer=THE_PEER)
        call.answered(200)

    call_span, request = the_span(kept.spans, f"GET {THE_ROUTE}"), the_span(kept.spans, "a request")
    assert call_span["kind"] == CLIENT
    assert call_span["attributes"] == {
        METHOD: "GET",
        ROUTE: THE_ROUTE,
        PEER_SERVICE: THE_PEER,
        STATUS_CODE: 200,
    }
    assert (call_span["trace_id"], call_span["parent_span_id"]) == (
        request["trace_id"],
        request["span_id"],
    )
    # The header names the call's own span, and the callee's span is its child.
    version, trace_id, span_id, flags = call.headers["traceparent"].split("-")
    assert (version, trace_id, span_id) == ("00", call_span["trace_id"], call_span["span_id"])
    assert int(flags, 16) & 1 == 1
    assert set(call.headers) == {"traceparent"}
    assert_beside_the_standard(kept.spans)


def test_a_call_that_raised_is_an_error_by_the_class_of_what_raised() -> None:
    kept = Kept()
    with kept.tracing.tracer.start_as_current_span("a request"):
        call = a_call(kept.tracing, "GET", THE_ROUTE, peer=THE_PEER)
        call.failed(Away(f"cannot reach http://account-service:8002/api/v1/accounts/{AN_ACCOUNT}"))

    call_span = the_span(kept.spans, f"GET {THE_ROUTE}")
    assert call_span["attributes"][ERROR_TYPE] == "Away"
    assert (call_span["status"], call_span["description"], call_span["events"]) == (
        ERROR,
        None,
        0,
    )
    # The address that was called names an account: none of it is on the span.
    assert AN_ACCOUNT not in json.dumps(kept.spans)


@pytest.mark.parametrize(
    ("status", "an_error"), [(200, False), (404, False), (409, False), (500, True), (503, True)]
)
def test_a_call_answered_with_500_or_more_is_an_error_and_one_answered_with_less_is_not(
    status: int, an_error: bool
) -> None:
    kept = Kept()
    with kept.tracing.tracer.start_as_current_span("a request"):
        a_call(kept.tracing, "GET", THE_ROUTE, peer=THE_PEER).answered(status)

    call_span = the_span(kept.spans, f"GET {THE_ROUTE}")
    assert call_span["attributes"][STATUS_CODE] == status
    assert (call_span["status"] == ERROR) is an_error
    assert (call_span["attributes"].get(ERROR_TYPE) == str(status)) is an_error


def test_a_call_made_outside_every_span_has_none_and_travels_with_no_context() -> None:
    kept = Kept()
    untraced = Tracing(SERVICE, endpoint=None, version="1.0", environment="test")

    outside = a_call(kept.tracing, "GET", THE_ROUTE, peer=THE_PEER)
    outside.answered(200)
    with kept.tracing.tracer.start_as_current_span("a request"):
        given_none = a_call(None, "GET", THE_ROUTE, peer=THE_PEER)
        where_no_endpoint = a_call(untraced, "GET", THE_ROUTE, peer=THE_PEER)

    calls = (outside, given_none, where_no_endpoint)
    assert [call.headers for call in calls] == [{}, {}, {}]
    assert all(call is NO_CALL for call in calls)
    assert [span["name"] for span in kept.spans] == ["a request"]


def test_the_one_called_continues_the_trace_of_the_one_that_called() -> None:
    """Two applications with the service's own middleware, as two services are.

    The first makes a call, and the second is called.
    """
    caller, callee = Kept(), Kept()
    with served(caller.tracing) as (client, _), served(callee.tracing) as (other, _):

        @client.app.post("/api/v1/calls")
        def make_a_call() -> dict[str, int]:
            call = a_call(caller.tracing, "GET", "/api/v1/accounts/{account_id}", peer=SERVICE)
            answered = other.get("/api/v1/accounts/123", headers=call.headers)
            call.answered(answered.status_code)
            return {"status": answered.status_code}

        answered = client.post("/api/v1/calls")

    assert (answered.status_code, answered.json()) == (200, {"status": 200})
    request = the_span(caller.spans, "POST /api/v1/calls")
    call = the_span(caller.spans, "GET /api/v1/accounts/{account_id}")
    called = the_span(callee.spans, "GET /api/v1/accounts/{account_id}")
    assert (call["kind"], called["kind"]) == (CLIENT, SERVER)
    assert (call["trace_id"], call["parent_span_id"]) == (request["trace_id"], request["span_id"])
    assert (called["trace_id"], called["parent_span_id"]) == (call["trace_id"], call["span_id"])
    # The path of the call is nowhere: the call is named by the route, and not by what was sent.
    assert "/api/v1/accounts/123" not in json.dumps(caller.spans)


# --- a message ---


THE_TOPIC = "account.events.v1"


def test_a_message_is_processed_in_the_trace_of_the_request_that_caused_it(tmp_path: Path) -> None:
    kept, engine = Kept(), a_database(tmp_path)
    kept.tracing.watch_database(engine)
    # What the service that published the event kept with it, in the request that recorded it.
    with kept.tracing.tracer.start_as_current_span("a request"):
        kept_with_the_event = trace_parent_of_the_span_open()
    with handling(kept.tracing, kept_with_the_event, THE_TOPIC):
        inside = span_open()
        write(engine)

    request = the_span(kept.spans, "a request")
    message = the_span(kept.spans, f"process {THE_TOPIC}")
    statement = the_span(kept.spans, "INSERT")
    assert message["kind"] == CONSUMER
    assert message["attributes"] == {
        MESSAGING_SYSTEM: "kafka",
        MESSAGING_DESTINATION: THE_TOPIC,
        MESSAGING_OPERATION: "process",
    }
    assert (message["trace_id"], message["parent_span_id"]) == (
        request["trace_id"],
        request["span_id"],
    )
    # The handling's statements are under its span, and a line written in it
    # carries its two ids.
    assert (statement["trace_id"], statement["parent_span_id"]) == (
        message["trace_id"],
        message["span_id"],
    )
    assert inside == (message["trace_id"], message["span_id"])
    assert span_open() is None
    assert_beside_the_standard(kept.spans)
    assert AN_ACCOUNT not in json.dumps(kept.spans)


@pytest.mark.parametrize("came_with", [None, "junk", f"00-{'0' * 32}-{A_CALLERS_SPAN}-01"])
def test_a_message_that_travelled_with_no_context_is_processed_in_a_trace_of_its_own(
    came_with: str | None,
) -> None:
    kept = Kept()
    with handling(kept.tracing, came_with, THE_TOPIC):
        pass

    (message,) = kept.spans
    assert (message["name"], message["parent_span_id"]) == (f"process {THE_TOPIC}", "")


def test_a_handling_that_raises_says_the_class_of_what_raised_and_the_exception_goes_on() -> None:
    kept = Kept()
    with pytest.raises(Away):
        with handling(kept.tracing, THE_CALLER, THE_TOPIC):
            raise Away(f"a bug, on the account {AN_ACCOUNT}")

    (message,) = kept.spans
    assert message["attributes"][ERROR_TYPE] == "Away"
    assert (message["status"], message["description"], message["events"]) == (ERROR, None, 0)
    assert AN_ACCOUNT not in json.dumps(kept.spans)
    assert span_open() is None


def test_what_the_delivery_says_of_a_failure_it_deals_with_is_inside_the_span() -> None:
    """The delivery catches the handling's exception, writes its line and decides.

    All of it is under the message's span.
    """
    kept = Kept()
    with handling(kept.tracing, THE_CALLER, THE_TOPIC) as message:
        assert message is not None
        try:
            raise Away(f"a bug, on the account {AN_ACCOUNT}")
        except Away as error:
            inside = span_open()
            message.failed(error)

    (one,) = kept.spans
    # The line the delivery writes here carries the ids of the message's span.
    assert inside == (one["trace_id"], one["span_id"])
    assert (one["attributes"][ERROR_TYPE], one["status"], one["events"]) == ("Away", ERROR, 0)
    assert AN_ACCOUNT not in json.dumps(kept.spans)
    assert span_open() is None


def test_where_no_endpoint_is_configured_a_message_is_handled_with_nothing_open() -> None:
    untraced = Tracing(SERVICE, endpoint=None, version="1.0", environment="test")

    with handling(untraced, THE_CALLER, THE_TOPIC) as message:
        assert (message, span_open()) == (None, None)
    with handling(None, THE_CALLER, THE_TOPIC) as message:
        assert (message, span_open()) == (None, None)


def test_a_failure_of_the_tracing_itself_reaches_no_call_and_no_handling(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    kept = Kept()

    def broken(*_arguments: object) -> None:
        raise RuntimeError("the tracing broke")

    monkeypatch.setattr(the_tracing.trace, "set_span_in_context", broken)
    with kept.tracing.tracer.start_as_current_span("a request"), caplog.at_level(
        logging.ERROR, logger="app.infrastructure.tracing"
    ):
        call = a_call(kept.tracing, "GET", THE_ROUTE, peer=THE_PEER)
        call.answered(200)
        with handling(kept.tracing, THE_CALLER, THE_TOPIC):
            inside = span_open()

    request = the_span(kept.spans, "a request")
    # The call was made with no span and no header; the handling ran with the
    # request's span open and not its own.
    assert (call is NO_CALL, call.headers) == (True, {})
    assert inside == (request["trace_id"], request["span_id"])
    assert [record.getMessage() for record in caplog.records] == [
        "the tracing failed; its spans may be incomplete"
    ]


# --- what is kept with an event, and how it travels ---


def test_nothing_is_kept_with_an_event_recorded_outside_every_span() -> None:
    assert trace_parent_of_the_span_open() is None


def test_what_is_kept_with_an_event_names_the_span_open_when_it_was_recorded() -> None:
    kept = Kept()
    with kept.tracing.tracer.start_as_current_span("a request"):
        kept_with_the_event = trace_parent_of_the_span_open()
        inside = span_open()

    assert kept_with_the_event is not None
    version, trace_id, span_id, flags = kept_with_the_event.split("-")
    assert (version, trace_id, span_id) == ("00", inside[0], inside[1])
    assert int(flags, 16) & 1 == 1
    assert len(kept_with_the_event) == the_tracing.LONGEST_TRACE_PARENT


def test_what_is_kept_with_an_event_travels_in_a_record_header_and_back() -> None:
    kept = Kept()
    with kept.tracing.tracer.start_as_current_span("a request"):
        in_the_record = record_headers(trace_parent_of_the_span_open())
    with handling(kept.tracing, trace_parent_in(in_the_record), THE_TOPIC):
        pass

    request = the_span(kept.spans, "a request")
    message = the_span(kept.spans, f"process {THE_TOPIC}")
    assert in_the_record is not None
    assert [name for name, _ in in_the_record] == ["traceparent"]
    assert (message["trace_id"], message["parent_span_id"]) == (
        request["trace_id"],
        request["span_id"],
    )
    assert (trace_parent_in([]), trace_parent_in(None), record_headers(None)) == (None, None, None)


def test_a_header_a_record_came_with_and_holds_no_value_is_as_none() -> None:
    """The Kafka client gives None for a header that was sent with no value. To
    fail on one would fail the poll that read it, again at that offset at
    every reconnect."""
    assert trace_parent_in([("traceparent", None)]) is None
    assert trace_parent_in([("x-kafka", None), ("traceparent", THE_CALLER.encode())]) == THE_CALLER


# --- a record published ---


def recorded_in(kept: Kept) -> str:
    """What is kept with an event: the context of a request's span, open when it was recorded.

    The publisher runs in a thread of the service's own, later, where no span
    is open: what it is given is this.
    """
    with kept.tracing.tracer.start_as_current_span("a request"):
        kept_with_the_event = trace_parent_of_the_span_open()
    assert kept_with_the_event is not None
    return kept_with_the_event


def the_publishings(kept: Kept) -> list[dict[str, Any]]:
    return [held for held in kept.spans if held["name"] == f"publish {THE_TOPIC}"]


def test_a_record_is_published_in_the_trace_of_the_request_that_recorded_its_event() -> None:
    kept = Kept()

    with publishing(kept.tracing, recorded_in(kept), THE_TOPIC) as publish:
        inside = span_open()
        in_the_record = publish.headers

    request = the_span(kept.spans, "a request")
    published = the_publishings(kept)[0]
    assert published["kind"] == PRODUCER
    assert published["attributes"] == {
        MESSAGING_SYSTEM: "kafka",
        MESSAGING_DESTINATION: THE_TOPIC,
        MESSAGING_OPERATION: "publish",
    }
    assert (published["trace_id"], published["parent_span_id"]) == (
        request["trace_id"],
        request["span_id"],
    )
    # The record carries the publishing's own context, and nothing else; and
    # the span is never the current one.
    assert [name for name, _ in in_the_record] == ["traceparent"]
    version, trace_id, span_id, flags = in_the_record[0][1].decode().split("-")
    assert (trace_id, span_id) == (published["trace_id"], published["span_id"])
    assert inside is None
    assert span_open() is None
    assert_beside_the_standard(kept.spans)


def test_the_message_is_processed_under_the_publishing_of_its_record() -> None:
    """The trace is one from the request that recorded the event to the service that processed it."""
    kept = Kept()
    with publishing(kept.tracing, recorded_in(kept), THE_TOPIC) as publish:
        in_the_record = publish.headers
    with handling(kept.tracing, trace_parent_in(in_the_record), THE_TOPIC):
        pass

    request = the_span(kept.spans, "a request")
    published = the_publishings(kept)[0]
    message = the_span(kept.spans, f"process {THE_TOPIC}")
    assert (message["trace_id"], message["parent_span_id"]) == (
        published["trace_id"],
        published["span_id"],
    )
    assert request["trace_id"] == message["trace_id"]


def test_each_attempt_to_publish_a_record_is_a_span_of_its_own() -> None:
    """A send that fails is tried again on a later cycle: each attempt is a span, as each is a count."""
    kept = Kept()
    kept_with_the_event = recorded_in(kept)
    for _ in range(2):
        with pytest.raises(Away):
            with publishing(kept.tracing, kept_with_the_event, THE_TOPIC):
                raise Away("the broker is away")
    with publishing(kept.tracing, kept_with_the_event, THE_TOPIC):
        pass

    request = the_span(kept.spans, "a request")
    attempts = the_publishings(kept)
    assert len({held["span_id"] for held in attempts}) == 3
    assert {(held["trace_id"], held["parent_span_id"]) for held in attempts} == {
        (request["trace_id"], request["span_id"])
    }
    assert [held["status"] for held in attempts] == [ERROR, ERROR, UNSET]


def test_a_publishing_that_raises_says_the_class_of_what_raised_and_the_exception_goes_on() -> None:
    kept = Kept()
    with pytest.raises(Away):
        with publishing(kept.tracing, recorded_in(kept), THE_TOPIC):
            raise Away(f"the record of the account {AN_ACCOUNT} was not taken")

    (published,) = the_publishings(kept)
    assert published["attributes"][ERROR_TYPE] == "Away"
    assert (published["status"], published["description"], published["events"]) == (ERROR, None, 0)
    assert AN_ACCOUNT not in json.dumps(kept.spans)
    assert span_open() is None


@pytest.mark.parametrize(
    "kept_with_the_event",
    [None, "", "junk", f"00-{'0' * 32}-{A_CALLERS_SPAN}-01"],
    ids=["none", "empty", "not-as-w3c-writes-one", "a-trace-of-zero"],
)
def test_an_event_recorded_outside_every_span_is_published_with_no_span(
    kept_with_the_event: str | None,
) -> None:
    """The record travels with what was kept, as before the publishing had a span: nothing that names one."""
    kept = Kept()

    with publishing(kept.tracing, kept_with_the_event, THE_TOPIC) as publish:
        inside = span_open()

    assert kept.spans == []
    assert publish.headers == record_headers(kept_with_the_event)
    assert inside is None


def test_where_no_endpoint_is_configured_a_record_is_published_with_nothing_made() -> None:
    untraced = Tracing(SERVICE, endpoint=None, version="1.0", environment="test")

    for tracing in (untraced, None):
        with publishing(tracing, THE_CALLER, THE_TOPIC) as publish:
            assert span_open() is None
        assert publish.headers == [("traceparent", THE_CALLER.encode())]


def test_a_failure_of_the_tracing_itself_reaches_no_publishing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    kept = Kept()

    def broken(*_arguments: object) -> None:
        raise RuntimeError("the tracing broke")

    monkeypatch.setattr(the_tracing.trace, "set_span_in_context", broken)
    with caplog.at_level(logging.ERROR, logger="app.infrastructure.tracing"):
        with publishing(kept.tracing, THE_CALLER, THE_TOPIC) as publish:
            inside = span_open()

    # The record goes with what the event kept, as where no span is made; and
    # the span that was begun is dropped, as one never ended is.
    assert publish.headers == [("traceparent", THE_CALLER.encode())]
    assert (inside, kept.spans) == (None, [])
    assert [record.getMessage() for record in caplog.records] == [
        "the tracing failed; its spans may be incomplete"
    ]


def test_every_attribute_is_opentelemetry_s_own_name() -> None:
    """No name is the service's invention: each is in the semantic conventions the SDK brings."""
    from opentelemetry.semconv._incubating.attributes import (
        messaging_attributes,
        peer_attributes,
    )
    from opentelemetry.semconv.attributes import (
        db_attributes,
        deployment_attributes,
        error_attributes,
        http_attributes,
        service_attributes,
        url_attributes,
    )

    assert (METHOD, ROUTE, STATUS_CODE) == (
        http_attributes.HTTP_REQUEST_METHOD,
        http_attributes.HTTP_ROUTE,
        http_attributes.HTTP_RESPONSE_STATUS_CODE,
    )
    assert (SCHEME, ERROR_TYPE) == (url_attributes.URL_SCHEME, error_attributes.ERROR_TYPE)
    assert (SYSTEM, OPERATION, NAMESPACE) == (
        db_attributes.DB_SYSTEM_NAME,
        db_attributes.DB_OPERATION_NAME,
        db_attributes.DB_NAMESPACE,
    )
    assert (NAME, VERSION, ENVIRONMENT) == (
        service_attributes.SERVICE_NAME,
        service_attributes.SERVICE_VERSION,
        deployment_attributes.DEPLOYMENT_ENVIRONMENT_NAME,
    )
    assert PEER_SERVICE == peer_attributes.PEER_SERVICE
    assert (MESSAGING_SYSTEM, MESSAGING_DESTINATION, MESSAGING_OPERATION) == (
        messaging_attributes.MESSAGING_SYSTEM,
        messaging_attributes.MESSAGING_DESTINATION_NAME,
        messaging_attributes.MESSAGING_OPERATION_NAME,
    )


def test_on_the_wire_a_message_is_a_consumer_s_span_under_the_context_its_record_carried() -> None:
    with a_collector() as collector:
        tracing = Tracing(SERVICE, endpoint=collector.url, version="1.2.3", environment="test")
        with handling(tracing, THE_CALLER, THE_TOPIC):
            pass
        tracing.stop()

    (message,) = as_sent(collector)
    assert (message["service"], message["name"], message["kind"]) == (
        SERVICE,
        f"process {THE_TOPIC}",
        CONSUMER,
    )
    assert (message["trace_id"], message["parent_span_id"]) == (A_TRACE, A_CALLERS_SPAN)


def test_on_the_wire_a_record_s_publishing_is_a_producer_s_span_under_the_context_its_event_kept() -> (
    None
):
    with a_collector() as collector:
        tracing = Tracing(SERVICE, endpoint=collector.url, version="1.2.3", environment="test")
        with publishing(tracing, THE_CALLER, THE_TOPIC):
            pass
        tracing.stop()

    (published,) = as_sent(collector)
    assert (published["service"], published["name"], published["kind"]) == (
        SERVICE,
        f"publish {THE_TOPIC}",
        PRODUCER,
    )
    assert (published["trace_id"], published["parent_span_id"]) == (A_TRACE, A_CALLERS_SPAN)


# --- keeping to the standard ---


def test_no_span_is_made_nor_written_upon_but_where_the_standard_is_kept() -> None:
    """A span is started, and written upon, in the tracing module and by the request's middleware alone.

    A span made anywhere else would be out of reach of what these two keep to.
    """
    making = {"start_span", "start_as_current_span"}
    writing = {"set_attribute", "set_attributes", "update_name", "set_status", "add_event"}
    allowed = {
        "infrastructure/tracing.py": making | writing,
        "presentation/middleware.py": making | writing,
    }
    for path in sorted((ROOT / "app").rglob("*.py")):
        where = path.relative_to(ROOT / "app").as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                made = {node.func.attr} & (making | writing)
                assert not made or made <= allowed.get(where, set()), (where, node.lineno, made)
