"""The spans, held to the traces standard. The same file is in every service.

Nothing of the platform is needed. A span is read from one kept in memory;
what a service sends is read from a Collector of the test's own; a request is
made to an application the size of a test; the database is SQLite in a file
of the test's.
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
from app.infrastructure.logging import REQUEST_ID, SPAN_ID, TRACE_ID, the_log_handler
from app.infrastructure.tracing import (
    ENVIRONMENT,
    ERROR_TYPE,
    METHOD,
    NAME,
    NAMESPACE,
    OPERATION,
    ROUTE,
    SCHEME,
    STATUS_CODE,
    SYSTEM,
    VERSION,
    Tracing,
    operation_of,
)
from app.presentation.middleware import RequestLoggingMiddleware, RequestTracingMiddleware
from tests.support.logging import assert_all_beside_the_standard, one_line
from tests.support.tracing import (
    CLIENT,
    ERROR,
    INTERNAL,
    ON_THE_RESOURCE,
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
