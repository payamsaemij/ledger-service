"""The log, held to the logging standard. The same file is in every service.

Nothing of the platform is needed. A line is read from a string the handler
writes to; a request is made to an application the size of a test; the
database is SQLite in memory. The server is started once, in a process of its
own: what uvicorn adds to a service's log can be read only where uvicorn runs.
"""

import ast
import contextvars
import io
import json
import logging
import socket
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.context import attach, detach
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from app.infrastructure import logging as the_logging
from app.infrastructure.logging import (
    ENVELOPE,
    KAFKA_LINES_EVERY_SECONDS,
    LEVELS,
    OTEL_LINES_EVERY_SECONDS,
    REDACTED,
    REQUEST_ID,
    SENSITIVE,
    SPAN_ID,
    TEXT_LIMIT,
    TRACE_ID,
    InRequest,
    JsonFormatter,
    NotRepeated,
    Throttled,
    configure_logging,
    failure_written,
    is_sensitive,
    span_open,
    the_log_handler,
)
from app.presentation.middleware import RequestLoggingMiddleware
from tests.support.logging import (
    TIMESTAMP,
    assert_all_beside_the_standard,
    assert_beside_the_standard,
    lines_of,
    one_line,
    read,
)

ROOT = Path(__file__).resolve().parents[2]
SERVICE = "the-service"
OWN = "app.logging-test"
KAFKA_LOGGERS = ("kafka.conn", "kafka.client")
OTEL_LOGGERS = (
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.sdk.trace.export",
)
AN_ID = "trace-12345678"

current: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)

LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
LOG_KEYWORDS = {"extra", "exc_info", "stack_info", "stacklevel"}
#: What a call named like a log call and not being one says on its line.
NOT_A_LOG_CALL = "# not a log call"
#: What a field may not be named after: the logging module refuses the first
#: kind when the line is made, the formatter keeps the second for the envelope,
#: and the trace's two ids come from the span open, and from nowhere else.
TAKEN = (
    frozenset(vars(logging.LogRecord("a", 0, "b", 0, "c", None, None)))
    | {"message", "asctime"}
    | set(ENVELOPE)
    | {TRACE_ID, SPAN_ID}
)


class State(Enum):
    OPEN = "open"


@dataclass
class Customer:
    name: str
    email: str


class Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("there is no text for this")


ANOTHER_EMAIL = "@".join(("named.person", "example.com"))


class RefusedByTheDatabase(Exception):
    """The shape the PostgreSQL driver's errors have: a second line of detail."""

    def __str__(self) -> str:
        said = 'duplicate key value violates unique constraint "customers_email_key"'
        return f"{said}\nDETAIL:  Key (email)=({ANOTHER_EMAIL}) already exists."


class Away(Exception):
    """What a lost database raises, as a handler of the service's sees it."""


class WithRequestId(BaseHTTPMiddleware):
    """What each service does around its requests: an id on the request's state, on the context and on the answer."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = request.headers.get("x-request-id") or "minted-0001"
        request.state.request_id = request_id
        token = current.set(request_id)
        try:
            response = await call_next(request)
        finally:
            current.reset(token)
        response.headers["X-Request-ID"] = request_id
        return response


def answered_for(request: Request, error: Exception) -> JSONResponse:
    """What a handler does when it answers for a failure: leaves the error for the request's line."""
    request.state.failure = error
    return JSONResponse({"detail": "try again later"}, status_code=503)


def an_application() -> FastAPI:
    """An application the size of a test, with the middleware the service runs."""
    application = FastAPI()
    application.add_middleware(WithRequestId)
    application.add_middleware(RequestLoggingMiddleware)
    inner = APIRouter(prefix="/api/v1")

    @inner.get("/things/{thing_id}")
    def read(thing_id: str) -> dict[str, str]:
        logging.getLogger("app.thing").info("a thing was read", extra={"thing_id": thing_id})
        return {"thing_id": thing_id}

    @inner.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "alive"}

    @inner.get("/health/ready")
    def not_ready() -> JSONResponse:
        return JSONResponse({"status": "unavailable"}, status_code=503)

    @inner.get("/refused")
    def refused() -> dict[str, str]:
        raise HTTPException(status_code=409, detail="refused")

    @inner.get("/broken")
    def broken() -> dict[str, str]:
        raise RuntimeError("a bug in the service")

    @inner.get("/away")
    def away() -> dict[str, str]:
        raise Away("the database is away")

    @inner.get("/slow")
    def slow() -> dict[str, bool]:
        time.sleep(0.02)
        return {"slow": True}

    @inner.get("/cut-short")
    def cut_short() -> StreamingResponse:
        def pieces() -> Iterator[bytes]:
            yield b"first"
            raise RuntimeError("the stream broke")

        return StreamingResponse(pieces())

    @application.get("/metrics")
    def scraped() -> dict[str, bool]:
        return {"scraped": True}

    application.include_router(inner)
    application.add_exception_handler(Away, answered_for)
    return application


@contextmanager
def a_log(
    *,
    names: tuple[str, ...] = (OWN,),
    clock: Callable[[], float] = time.monotonic,
    request_id: Callable[[], str | None] = current.get,
    heard_by_others: bool = True,
) -> Iterator[io.StringIO]:
    """The service's handler on loggers of the test's own, writing to a string.

    The root logger belongs to whoever runs the tests, so it is not touched
    here: what these loggers say is given to the test runner's handlers as
    well, unless ``heard_by_others`` says not.
    """

    sink = io.StringIO()
    handler = the_log_handler(SERVICE, request_id=request_id, stream=sink, clock=clock)
    loggers = [logging.getLogger(name) for name in names]
    levels = [logger.level for logger in loggers]
    propagates = [logger.propagate for logger in loggers]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        logger.propagate = heard_by_others
    try:
        yield sink
    finally:
        for logger, level, was_propagating in zip(loggers, levels, propagates, strict=True):
            logger.removeHandler(handler)
            logger.setLevel(level)
            logger.propagate = was_propagating
        handler.close()


@pytest.fixture()
def served(caplog: pytest.LogCaptureFixture) -> Iterator[tuple[TestClient, io.StringIO]]:
    """The application under the test client, with the service's handler on the root logger for this test only."""
    sink = io.StringIO()
    handler = the_log_handler(SERVICE, request_id=current.get, stream=sink)
    own = logging.getLogger("app")
    level = own.level
    own.setLevel(
        logging.INFO
    )  # the service's own lines only: a library's INFO is not heard, as when it runs
    logging.getLogger().addHandler(handler)
    try:
        yield TestClient(an_application(), raise_server_exceptions=False), sink
        own.setLevel(level)
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()


def the_line(sink: io.StringIO, message: str) -> dict[str, Any]:
    """The one line of a message, as the object it holds."""
    return one_line(read(sink.getvalue()), message)


def written(_level: int, _phrase: str, **fields: Any) -> dict[str, Any]:
    """What the formatter writes for one record made by hand."""
    record = logging.getLogger(OWN).makeRecord(
        OWN, _level, "x", 1, _phrase, None, None, extra=fields
    )
    return json.loads(JsonFormatter(SERVICE).format(record))


#: What the failed statement carries. Built here so that it stands in no line
#: of this file: a traceback shows the lines of the code it went through.
AN_EMAIL = "@".join(("first.customer", "example.com"))
A_NOTE = "line one\nline two"


def a_failed_statement() -> IntegrityError:
    """A statement the database refused, as SQLAlchemy hands it to the service."""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE customers (email TEXT NOT NULL UNIQUE, note TEXT)"))
        connection.execute(text("INSERT INTO customers VALUES (:email, 'x')"), {"email": AN_EMAIL})
    try:
        with engine.begin() as connection:
            connection.execute(
                text("INSERT INTO customers (email, note) VALUES (:email, :note)"),
                {"email": AN_EMAIL, "note": A_NOTE},
            )
    except IntegrityError as error:
        return error
    raise AssertionError("the statement was not refused")


def a_free_port() -> int:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return int(reservation.getsockname()[1])


def offences_in(tree: ast.AST, where: str, lines: list[str] | None = None) -> list[str]:
    """The log calls of one tree that break the rule, and the prints.

    A call is known as a log call by its name. One that is named like one and
    is not — a future's ``exception()`` — says so on its line.
    """
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute):
            name = node.func.attr
        elif isinstance(node.func, ast.Name):
            name = node.func.id
        else:
            continue
        if name == "print":
            found.append(f"{where}:{node.lineno}: print")
            continue
        if name not in LOG_METHODS:
            continue
        if lines and NOT_A_LOG_CALL in lines[node.lineno - 1]:
            continue
        message = node.args[1] if name == "log" else node.args[0] if node.args else None
        a_phrase = isinstance(message, ast.Constant) and isinstance(message.value, str)
        keywords = {keyword.arg for keyword in node.keywords}
        named_after = [
            key.value
            for keyword in node.keywords
            if keyword.arg == "extra" and isinstance(keyword.value, ast.Dict)
            for key in keyword.value.keys
            if isinstance(key, ast.Constant) and key.value in TAKEN
        ]
        if (
            not a_phrase
            or len(node.args) != (2 if name == "log" else 1)
            or not keywords <= LOG_KEYWORDS
            or named_after
        ):
            found.append(f"{where}:{node.lineno}: {ast.unparse(node)[:120]}")
    return found


# --- the line ---


def test_a_line_is_one_object_with_the_five_fields_in_order() -> None:
    with a_log() as sink:
        logging.getLogger(OWN).info("database connected")

    assert sink.getvalue().count("\n") == 1
    (line,) = read(sink.getvalue())
    assert list(line) == list(ENVELOPE)
    assert line["level"] == "info"
    assert line["service_name"] == SERVICE
    assert line["logger"] == OWN
    assert line["message"] == "database connected"


def test_the_timestamp_is_rfc_3339_in_utc_to_the_millisecond() -> None:
    record = logging.LogRecord(OWN, logging.INFO, "x", 1, "started", None, None)
    record.created = 0.0
    stamp = json.loads(JsonFormatter(SERVICE).format(record))["timestamp"]
    assert stamp == "1970-01-01T00:00:00.000Z"
    assert TIMESTAMP.fullmatch(stamp)

    record.created = 1765071723.456789
    stamp = json.loads(JsonFormatter(SERVICE).format(record))["timestamp"]
    assert stamp == "2025-12-07T01:42:03.456Z"


@pytest.mark.parametrize(
    "level, named",
    [
        (logging.DEBUG, "debug"),
        (logging.INFO, "info"),
        (logging.WARNING, "warning"),
        (logging.ERROR, "error"),
        (logging.CRITICAL, "critical"),
    ],
)
def test_each_level_is_written_by_its_own_name(level: int, named: str) -> None:
    assert written(level, "something happened")["level"] == named
    assert LEVELS == ("debug", "info", "warning", "error", "critical")


def test_the_fields_of_the_event_follow_in_their_own_names_and_kinds() -> None:
    line = written(
        logging.INFO,
        "a thing was opened",
        thing_id=UUID(int=7),
        status=State.OPEN,
        seen_at=datetime(2026, 12, 7, 1, 2, 3, 456000, tzinfo=UTC),
        attempts=2,
        retried=True,
        note=None,
        reference=b"abc",
        ratio=0.5,
    )

    assert list(line) == [
        *ENVELOPE,
        "thing_id",
        "status",
        "seen_at",
        "attempts",
        "retried",
        "note",
        "reference",
        "ratio",
    ]
    assert line["thing_id"] == "00000000-0000-0000-0000-000000000007"
    assert line["status"] == "open"
    assert (
        line["seen_at"] == "2026-12-07T01:02:03.456Z"
    )  # a moment is written as the line's own time is
    assert (line["attempts"], line["retried"], line["note"]) == (2, True, None)
    assert (line["reference"], line["ratio"]) == ("abc", 0.5)


def test_no_field_of_the_event_takes_the_place_of_one_of_the_five() -> None:
    line = written(logging.INFO, "started", level="verbose", service_name="another-service")

    assert list(line) == list(ENVELOPE)
    assert (line["level"], line["service_name"], line["message"]) == ("info", SERVICE, "started")


def test_no_field_may_take_the_place_of_one_of_the_five() -> None:
    """What the logging module itself refuses: a line of the service never raises over a field."""
    with pytest.raises(KeyError):
        logging.getLogger(OWN).makeRecord(
            OWN, logging.INFO, "x", 1, "started", None, None, extra={"name": "x"}
        )


def test_an_object_is_written_as_its_class_and_never_taken_apart() -> None:
    line = written(
        logging.INFO,
        "a customer arrived",
        customer=Customer("Named Person", "named@example.com"),
        error=ValueError("x"),
    )

    assert (line["customer"], line["error"]) == ("Customer", "ValueError")
    assert "Named Person" not in json.dumps(line)


@pytest.mark.parametrize("value, as_written", [(float("nan"), "nan"), (float("inf"), "inf")])
def test_what_is_not_a_number_is_written_as_its_text(value: float, as_written: str) -> None:
    line = written(logging.INFO, "a ratio was read", ratio=value)

    assert line["ratio"] == as_written
    assert json.dumps(line)  # what the standard calls nothing is still one object


def test_a_moment_written_naively_is_taken_as_utc_and_a_decimal_as_its_text() -> None:
    line = written(logging.INFO, "seen", at=datetime(2026, 12, 7, 1, 2, 3), price=Decimal("12.50"))

    assert (line["at"], line["price"]) == ("2026-12-07T01:02:03.000Z", "12.50")


def test_no_text_longer_than_the_limit_is_written_whole() -> None:
    # The standard's limit.
    assert TEXT_LIMIT == 8_192
    line = written(logging.INFO, "a note was kept", note="x" * (TEXT_LIMIT + 10))

    assert line["note"] == "x" * TEXT_LIMIT + " [truncated]"


def test_a_line_is_written_in_ascii_whatever_the_stream_might_read() -> None:
    with a_log() as sink:
        logging.getLogger(OWN).warning("a caller was refused", extra={"caller_name": "josé"})
    assert sink.getvalue().isascii()
    assert the_line(sink, "a caller was refused")["caller_name"] == "josé"


def test_a_line_that_cannot_be_written_says_so_and_nothing_is_raised() -> None:
    # Heard by the service's handler alone: a test runner's own handler refuses a
    # record it cannot format, where the service's drops nothing.
    with a_log(heard_by_others=False) as sink:
        logging.getLogger(OWN).info(Unprintable(), extra={"attempt": 3})

    line = the_line(sink, "a log line could not be written")
    assert (line["level"], line["service_name"], line["logger"]) == ("info", SERVICE, OWN)
    assert line["cause"] == "RuntimeError"


def test_a_line_the_stream_refuses_is_lost_and_what_logged_goes_on(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Telemetry must never break a service: the standard output can be closed, or
    have no room. What logged goes on, and the logging module reports what it could
    not write on the standard error, where it reports its own failures."""

    class Refuses(io.TextIOBase):
        def write(self, text: str) -> int:
            raise OSError("no space left on device")

    logger = logging.getLogger(OWN)
    level = logger.level
    handler = the_log_handler(SERVICE, request_id=lambda: None, stream=Refuses())
    logger.addHandler(handler)
    try:
        logger.setLevel(logging.DEBUG)
        logger.info("a thing happened")
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
        handler.close()

    said = capsys.readouterr().err
    assert "--- Logging error ---" in said
    assert "OSError: no space left on device" in said


# --- the request ---


def test_every_line_of_a_request_carries_its_id_and_no_other_line_does() -> None:
    def in_a_worker() -> None:
        logging.getLogger(OWN).info("in a worker thread")

    with a_log() as sink:
        logging.getLogger(OWN).info("outside any request")
        token = current.set(AN_ID)
        try:
            logging.getLogger(OWN).info("inside the request")
            # A worker the request's context was copied to sees the id as the request does.
            worker = threading.Thread(target=contextvars.copy_context().run, args=(in_a_worker,))
            worker.start()
            worker.join()
        finally:
            current.reset(token)
        logging.getLogger(OWN).info("after the request")

    lines = read(sink.getvalue())
    assert [line["message"] for line in lines] == [
        "outside any request",
        "inside the request",
        "in a worker thread",
        "after the request",
    ]
    assert [line.get(REQUEST_ID) for line in lines] == [None, AN_ID, AN_ID, None]
    assert list(lines[1]) == [*ENVELOPE, REQUEST_ID]


def test_an_id_given_by_the_caller_is_kept_as_it_is() -> None:
    record = logging.getLogger(OWN).makeRecord(
        OWN, logging.INFO, "x", 1, "said", None, None, extra={REQUEST_ID: "given-by-the-caller"}
    )

    assert InRequest(lambda: AN_ID).filter(record) is True
    assert record.request_id == "given-by-the-caller"


def test_a_reader_of_the_id_that_fails_keeps_the_line_from_being_lost() -> None:
    def broken() -> str | None:
        raise RuntimeError("nothing knows the request here")

    with a_log(request_id=broken) as sink:
        token = current.set(AN_ID)
        logging.getLogger(OWN).info("said while the reader was broken")
        current.reset(token)

    assert list(the_line(sink, "said while the reader was broken")) == list(ENVELOPE)


# --- the trace ---

#: A trace's id and a span's, as W3C writes them.
A_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
A_SPAN = "00f067aa0ba902b7"


@contextmanager
def a_span(trace_id: str = A_TRACE, span_id: str = A_SPAN) -> Iterator[None]:
    """A span open for the block, where OpenTelemetry looks for the one that is open.

    It records nothing, for no tracer is set up: it is there for its two ids,
    as a span of the service is once it is instrumented.

    OpenTelemetry's API is in a service by FastAPI's own dependency on it. The
    span is read through it as the service reads one, and not through a stand-in.
    """
    span = trace.NonRecordingSpan(
        trace.SpanContext(int(trace_id, 16), int(span_id, 16), is_remote=False)
    )
    token = attach(trace.set_span_in_context(span))
    try:
        yield
    finally:
        detach(token)


def test_every_line_written_while_a_span_is_open_carries_its_two_ids_and_no_other_line_does() -> None:
    def in_a_worker() -> None:
        logging.getLogger(OWN).info("in a worker thread")

    with a_log() as sink:
        logging.getLogger(OWN).info("outside any span")
        with a_span():
            logging.getLogger(OWN).info("inside the span")
            # A worker the context was copied to sees the span as the request does.
            worker = threading.Thread(target=contextvars.copy_context().run, args=(in_a_worker,))
            worker.start()
            worker.join()
        logging.getLogger(OWN).info("after the span")

    lines = read(sink.getvalue())
    assert [line["message"] for line in lines] == [
        "outside any span",
        "inside the span",
        "in a worker thread",
        "after the span",
    ]
    assert [line.get(TRACE_ID) for line in lines] == [None, A_TRACE, A_TRACE, None]
    assert [line.get(SPAN_ID) for line in lines] == [None, A_SPAN, A_SPAN, None]
    assert list(lines[1]) == [*ENVELOPE, TRACE_ID, SPAN_ID]


def test_the_two_ids_follow_the_requests_id_and_the_events_fields_follow_them() -> None:
    with a_log() as sink:
        with a_span():
            logging.getLogger(OWN).info("a background pass", extra={"event_id": "e-1"})
            token = current.set(AN_ID)
            logging.getLogger(OWN).info("said in both", extra={"event_id": "e-2"})
            current.reset(token)

    lines = read(sink.getvalue())
    assert list(lines[0]) == [*ENVELOPE, TRACE_ID, SPAN_ID, "event_id"]
    assert list(lines[1]) == [*ENVELOPE, REQUEST_ID, TRACE_ID, SPAN_ID, "event_id"]


def test_the_span_is_read_from_opentelemetry_as_w3c_names_its_two_ids() -> None:
    # Nothing is open here, as nothing is in a service before it is instrumented.
    assert span_open() is None
    with a_span():
        assert span_open() == (A_TRACE, A_SPAN)
    with a_span(trace_id="f" * 32, span_id="1"):
        assert span_open() == ("f" * 32, "0" * 15 + "1")


def test_where_opentelemetry_is_not_installed_no_line_carries_the_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A module found as None is what an import finds where nothing is installed.
    monkeypatch.setitem(sys.modules, "opentelemetry", None)
    assert span_open() is None

    with a_log() as sink:
        with a_span():
            logging.getLogger(OWN).info("said where the API is not installed")

    assert list(the_line(sink, "said where the API is not installed")) == list(ENVELOPE)


def test_a_reader_of_the_span_that_fails_keeps_the_line_from_being_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> tuple[str, str] | None:
        raise RuntimeError("nothing knows the span here")

    monkeypatch.setattr(the_logging, "span_open", broken)
    with a_log() as sink:
        logging.getLogger(OWN).info("said while the reader was broken")

    assert list(the_line(sink, "said while the reader was broken")) == list(ENVELOPE)


def test_the_rule_refuses_an_id_that_is_not_as_w3c_writes_it_or_is_out_of_its_place() -> None:
    shaped = written(logging.INFO, "a thing happened", **{TRACE_ID: A_TRACE, SPAN_ID: A_SPAN})
    assert_beside_the_standard(shaped, SERVICE)

    for wrong in (
        {**shaped, TRACE_ID: A_TRACE.upper()},
        {**shaped, TRACE_ID: "not-an-id"},
        {**shaped, SPAN_ID: "00f067aa"},
        {name: value for name, value in shaped.items() if name != TRACE_ID},  # a span of no trace
    ):
        with pytest.raises(AssertionError):
            assert_beside_the_standard(wrong, SERVICE)
    # Out of their place: after an event's field, or before the request's id.
    envelope = dict(list(shaped.items())[:5])
    for line in (
        {**envelope, "event_id": "e-1", TRACE_ID: A_TRACE, SPAN_ID: A_SPAN},
        {**envelope, TRACE_ID: A_TRACE, SPAN_ID: A_SPAN, REQUEST_ID: AN_ID},
    ):
        with pytest.raises(AssertionError, match="out of their order"):
            assert_beside_the_standard(line, SERVICE)


# --- exceptions ---


def a_value_error() -> ValueError:
    try:
        raise ValueError("a value the service could not use")
    except ValueError as error:
        return error


@pytest.mark.parametrize("level", [logging.WARNING, logging.ERROR, logging.CRITICAL])
def test_an_exception_is_named_by_its_type_and_its_message_and_an_error_adds_the_traceback(
    level: int,
) -> None:
    with a_log() as sink:
        logging.getLogger(OWN).log(level, "the sweep failed", exc_info=a_value_error())

    line = the_line(sink, "the sweep failed")
    named = ("ValueError", "a value the service could not use")
    assert (line["exception_type"], line["exception_message"]) == named
    if level >= logging.ERROR:
        assert line["exception_stacktrace"].startswith("Traceback (most recent call last):")
        assert line["exception_stacktrace"].endswith(
            "ValueError: a value the service could not use"
        )
    else:
        assert "exception_stacktrace" not in line


def test_what_a_failed_statement_carried_is_never_written() -> None:
    with a_log() as sink:
        logging.getLogger(OWN).exception(
            "a customer could not be saved", exc_info=a_failed_statement()
        )

    line = the_line(sink, "a customer could not be saved")
    assert line["exception_type"] == "IntegrityError"
    # What the database said stays; what the statement carried does not.
    assert (
        line["exception_message"]
        == "(sqlite3.IntegrityError) UNIQUE constraint failed: customers.email"
    )
    assert (
        "sqlalchemy.exc.IntegrityError: (sqlite3.IntegrityError) UNIQUE constraint failed"
        in line["exception_stacktrace"]
    )
    for carried in (AN_EMAIL, A_NOTE, "[SQL:", "[parameters:"):
        assert carried not in sink.getvalue(), carried


def test_the_databases_own_detail_of_what_it_refused_is_never_written_either() -> None:
    try:
        try:
            raise RefusedByTheDatabase()
        except RefusedByTheDatabase as cause:
            statement = "INSERT INTO customers (email) VALUES (?)"
            raise IntegrityError(statement, (ANOTHER_EMAIL,), cause) from cause
    except IntegrityError as error:
        with a_log() as sink:
            logging.getLogger(OWN).exception("a customer could not be saved", exc_info=error)

    line = the_line(sink, "a customer could not be saved")
    assert (
        'duplicate key value violates unique constraint "customers_email_key"'
        in line["exception_message"]
    )
    for carried in (ANOTHER_EMAIL, "DETAIL:", "[parameters:"):
        assert carried not in sink.getvalue(), carried


def test_a_failure_the_service_wrapped_keeps_its_words_and_loses_what_the_database_carried() -> (
    None
):
    try:
        try:
            raise a_failed_statement()
        except IntegrityError as cause:
            raise RuntimeError("the profile could not be saved") from cause
    except RuntimeError as error:
        with a_log() as sink:
            logging.getLogger(OWN).exception("a customer could not be saved", exc_info=error)

    line = the_line(sink, "a customer could not be saved")
    assert (line["exception_type"], line["exception_message"]) == (
        "RuntimeError",
        "the profile could not be saved",
    )
    assert "sqlalchemy.exc.IntegrityError" in line["exception_stacktrace"]
    assert AN_EMAIL not in sink.getvalue()


def test_a_statement_that_failed_and_will_be_retried_is_a_warning_without_a_traceback() -> None:
    with a_log() as sink:
        logging.getLogger(OWN).warning(
            "a statement failed; it is tried again", exc_info=a_failed_statement()
        )

    line = the_line(sink, "a statement failed; it is tried again")
    assert line["exception_type"] == "IntegrityError"
    assert "exception_stacktrace" not in line


# --- what is never written ---


@pytest.mark.parametrize(
    "name",
    [
        "password",
        "user_password",
        "Password",
        "passwordHash",
        "refreshToken",
        "X-Service-Token",
        "api_key",
        "credentials",
        "customer_pin",
        "Authorization",
        "tokens",
        "cvv2",
        "iban",
    ],
)
def test_a_field_whose_name_holds_a_secret_word_is_redacted_whatever_it_holds(name: str) -> None:
    line = written(logging.INFO, "a caller was checked", **{name: "the-value-it-holds"})

    assert line[name] == REDACTED
    assert is_sensitive(name)


@pytest.mark.parametrize("name", ["partition_key", "secretary", "topic", "method", "cursor"])
def test_a_field_whose_name_only_looks_like_one_keeps_its_value(name: str) -> None:
    assert written(logging.INFO, "said", **{name: "kept"})[name] == "kept"
    assert not is_sensitive(name)


def test_what_stands_in_for_a_secret_is_what_the_standard_says() -> None:
    assert REDACTED == "[redacted]"


def test_the_words_a_secret_is_kept_under_are_all_known() -> None:
    assert SENSITIVE >= {
        "password",
        "passcode",
        "token",
        "jwt",
        "secret",
        "api_key",
        "private_key",
        "authorization",
        "cookie",
        "credential",
        "pin",
        "cvv",
        "pan",
        "iban",
        "otp",
    }


def test_a_secret_inside_a_field_is_redacted_too() -> None:
    line = written(
        logging.INFO,
        "an outbound call was made",
        call={
            "path": "/api/v1/auth/me",
            "headers": {"Authorization": "Bearer something", "Accept": "json"},
        },
        tried=["one", {"password": "kept-in-no-log"}],
    )

    assert line["call"] == {
        "path": "/api/v1/auth/me",
        "headers": {"Authorization": REDACTED, "Accept": "json"},
    }
    assert line["tried"] == ["one", {"password": REDACTED}]
    assert "kept-in-no-log" not in json.dumps(line)


# --- a broker that is away ---


def test_fifty_lines_of_a_broker_away_are_one_line_and_ours_is_never_held_back() -> None:
    """The first line of the storm says why; the rest is dropped."""
    with a_log(names=(*KAFKA_LOGGERS, OWN)) as sink:
        for number in range(50):
            logging.getLogger("kafka.conn").error("connect attempt %d failed", number)
            logging.getLogger("kafka.client").warning("node down")
        logging.getLogger(OWN).error("a reconciliation failed")

    assert [(line["logger"], line["message"]) for line in read(sink.getvalue())] == [
        ("kafka.conn", "connect attempt 0 failed"),
        (OWN, "a reconciliation failed"),
    ]


def test_a_broker_that_comes_back_is_heard_of_within_one_window() -> None:
    now, clock = [100.0], (lambda: now[0])
    with a_log(names=KAFKA_LOGGERS, clock=clock) as sink:
        kafka = logging.getLogger("kafka.conn")
        kafka.error("connect attempt failed")
        now[0] += KAFKA_LINES_EVERY_SECONDS
        kafka.info("connection complete")

    assert [line["message"] for line in read(sink.getvalue())] == [
        "connect attempt failed",
        "connection complete",
    ]


def test_the_window_belongs_to_the_whole_family_and_to_nothing_else() -> None:
    throttle = Throttled("kafka", KAFKA_LINES_EVERY_SECONDS, clock=lambda: 100.0)
    kafka = logging.LogRecord("kafka.client", logging.WARNING, "k", 1, "node down", None, None)
    ours = logging.LogRecord(OWN, logging.ERROR, "a", 1, "matters", None, None)

    assert throttle.filter(kafka) is True
    assert [throttle.filter(kafka), throttle.filter(ours)] == [False, True]


# --- a collector that is away ---


def test_a_collector_that_is_away_is_heard_of_once_a_window_and_ours_is_never_held_back() -> None:
    """One batch is tried every five seconds, and a try is a few lines: the first line of each storm goes through."""
    with a_log(names=(*OTEL_LOGGERS, OWN)) as sink:
        for attempt in range(5):
            logging.getLogger(OTEL_LOGGERS[0]).warning("transient error, try %d", attempt)
            logging.getLogger(OTEL_LOGGERS[1]).error("the batch of try %d was not sent", attempt)
        logging.getLogger(OWN).error("a reconciliation failed")

    assert [(line["logger"], line["message"]) for line in read(sink.getvalue())] == [
        (OTEL_LOGGERS[0], "transient error, try 0"),
        (OWN, "a reconciliation failed"),
    ]


def test_a_collector_that_comes_back_is_heard_of_within_one_window() -> None:
    now, clock = [100.0], (lambda: now[0])
    with a_log(names=OTEL_LOGGERS, clock=clock) as sink:
        logging.getLogger(OTEL_LOGGERS[0]).warning("transient error")
        now[0] += OTEL_LINES_EVERY_SECONDS
        logging.getLogger(OTEL_LOGGERS[0]).info("the batch was sent")

    assert [line["message"] for line in read(sink.getvalue())] == [
        "transient error",
        "the batch was sent",
    ]


# --- the server's own line ---


def the_servers_line(error: BaseException | None) -> logging.LogRecord:
    """What uvicorn writes when a request ended in an exception."""
    info = (type(error), error, None) if error is not None else None
    return logging.LogRecord(
        "uvicorn.error", logging.ERROR, "u", 1, "Exception in ASGI application\n", None, info
    )


def test_the_server_does_not_write_a_second_time_a_failure_the_service_wrote() -> None:
    error = a_value_error()
    failure_written(error)

    assert NotRepeated().filter(the_servers_line(error)) is False


def test_a_failure_the_service_did_not_write_is_the_servers_to_report() -> None:
    written_by_the_service = a_value_error()
    failure_written(written_by_the_service)

    assert NotRepeated().filter(the_servers_line(a_value_error())) is True
    assert NotRepeated().filter(the_servers_line(None)) is True
    assert NotRepeated().filter(the_servers_line(written_by_the_service)) is False


@pytest.mark.parametrize("message", ["Shutting down", "Application startup failed. Exiting."])
def test_nothing_else_of_the_server_is_held_back(message: str) -> None:
    """Even about an exception the service wrote: another message is the server's."""
    error = Away("written by the service already")
    failure_written(error)
    record = logging.LogRecord(
        "uvicorn.error", logging.INFO, "u", 1, message, None, (Away, error, None)
    )

    assert NotRepeated().filter(record) is True


def test_an_exception_that_refuses_the_mark_still_leaves_the_service_unharmed() -> None:
    class Guarded(Exception):
        def __setattr__(self, name: str, value: Any) -> None:
            raise AttributeError("nothing is written on this one")

    error = Guarded("kept as it is")
    failure_written(error)  # nothing is raised into the request that failed

    assert NotRepeated().filter(the_servers_line(error)) is True


def test_nothing_changes_where_logging_is_configured_already() -> None:
    """Whoever runs the process — a test runner, a host — owns the root logger."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    server = logging.getLogger("uvicorn.error")
    server_handlers, propagates = server.handlers[:], server.propagate
    access = logging.getLogger("uvicorn.access")
    # Whatever an earlier test — or the import of the service's own app — left.
    was_disabled, access.disabled = access.disabled, False

    try:
        configure_logging(SERVICE, request_id=current.get)
        assert root.handlers == handlers
        assert root.level == level
        assert server.handlers == server_handlers
        assert server.propagate == propagates
        assert not access.disabled
    finally:
        access.disabled = was_disabled


# --- the line of a request ---


def test_a_request_leaves_one_line_with_its_method_route_status_time_and_id(
    served: tuple[TestClient, io.StringIO],
) -> None:
    client, sink = served
    assert client.get("/api/v1/things/abc", headers={"X-Request-ID": AN_ID}).status_code == 200

    lines = assert_all_beside_the_standard(sink.getvalue(), SERVICE)
    line = one_line(lines, "request answered")
    assert list(line) == [*ENVELOPE, REQUEST_ID, "method", "route", "status", "duration_ms"]
    assert (line["level"], line["logger"]) == ("info", "app.presentation.middleware")
    assert (line["method"], line["route"], line["status"]) == (
        "GET",
        "/api/v1/things/{thing_id}",
        200,
    )
    assert isinstance(line["duration_ms"], int)
    assert line[REQUEST_ID] == AN_ID
    # What the route wrote while serving the request carries the same id, from a worker thread.
    inside = one_line(lines, "a thing was read")
    assert (inside[REQUEST_ID], inside["thing_id"]) == (AN_ID, "abc")
    # The path as it was sent is not in the request's line.
    assert "abc" not in json.dumps(line)
    assert len(lines) == 2


def test_a_request_served_inside_a_span_leaves_its_line_with_the_three_ids() -> None:
    async def in_a_span(scope, receive, send) -> None:
        # What the tracing middleware is: a span open around the whole of the
        # request, outside the middleware that writes its line.
        with a_span():
            await an_application()(scope, receive, send)

    sink = io.StringIO()
    handler = the_log_handler(SERVICE, request_id=current.get, stream=sink)
    own = logging.getLogger("app")
    level = own.level
    own.setLevel(logging.INFO)
    logging.getLogger().addHandler(handler)
    try:
        client = TestClient(in_a_span, raise_server_exceptions=False)
        answered = client.get("/api/v1/things/abc", headers={"X-Request-ID": AN_ID})
    finally:
        logging.getLogger().removeHandler(handler)
        own.setLevel(level)
        handler.close()

    assert answered.status_code == 200
    lines = assert_all_beside_the_standard(sink.getvalue(), SERVICE)
    line = one_line(lines, "request answered")
    assert list(line) == [
        *ENVELOPE,
        REQUEST_ID,
        TRACE_ID,
        SPAN_ID,
        "method",
        "route",
        "status",
        "duration_ms",
    ]
    assert (line[REQUEST_ID], line[TRACE_ID], line[SPAN_ID]) == (AN_ID, A_TRACE, A_SPAN)
    # What the route wrote while serving the request carries the same three.
    assert list(one_line(lines, "a thing was read")) == [
        *ENVELOPE,
        REQUEST_ID,
        TRACE_ID,
        SPAN_ID,
        "thing_id",
    ]


def test_a_request_with_no_id_of_its_own_is_given_one(
    served: tuple[TestClient, io.StringIO],
) -> None:
    client, sink = served
    client.get("/api/v1/things/abc")

    assert one_line(read(sink.getvalue()), "request answered")[REQUEST_ID] == "minted-0001"


def test_a_request_that_matched_no_route_is_unmatched_and_its_path_is_not_written(
    served: tuple[TestClient, io.StringIO],
) -> None:
    client, sink = served
    assert client.get("/api/v1/nothing-here/secret-account-number").status_code == 404

    line = one_line(read(sink.getvalue()), "request answered")
    assert (line["level"], line["route"], line["status"]) == ("warning", "unmatched", 404)
    assert "secret-account-number" not in sink.getvalue()


def test_a_passing_probe_and_a_passing_scrape_say_nothing_and_one_that_fails_is_logged(
    served: tuple[TestClient, io.StringIO],
) -> None:
    client, sink = served
    assert client.get("/api/v1/health/live").status_code == 200
    assert client.get("/metrics").status_code == 200
    assert sink.getvalue() == ""

    assert client.get("/api/v1/health/ready").status_code == 503
    line = one_line(read(sink.getvalue()), "request answered")
    assert (line["level"], line["route"], line["status"]) == ("error", "/api/v1/health/ready", 503)


def test_a_refusal_is_a_warning_and_a_failure_an_error(
    served: tuple[TestClient, io.StringIO],
) -> None:
    client, sink = served
    assert client.get("/api/v1/refused").status_code == 409

    line = one_line(read(sink.getvalue()), "request answered")
    assert (line["level"], line["route"], line["status"]) == ("warning", "/api/v1/refused", 409)


def test_a_request_that_ends_in_an_exception_leaves_one_error_line_with_the_exception(
    served: tuple[TestClient, io.StringIO],
) -> None:
    client, sink = served
    assert client.get("/api/v1/broken", headers={"X-Request-ID": AN_ID}).status_code == 500

    lines = assert_all_beside_the_standard(sink.getvalue(), SERVICE)
    assert [line["level"] for line in lines] == ["error"]
    line = lines[0]
    assert line["message"] == "request failed"
    assert (line["route"], line["status"], line[REQUEST_ID]) == ("/api/v1/broken", 500, AN_ID)
    assert (line["exception_type"], line["exception_message"]) == (
        "RuntimeError",
        "a bug in the service",
    )
    assert line["exception_stacktrace"].startswith("Traceback (most recent call last):")
    assert line["exception_stacktrace"].endswith("RuntimeError: a bug in the service")


def test_a_failure_a_handler_answers_for_is_in_the_requests_line(
    served: tuple[TestClient, io.StringIO],
) -> None:
    """The service answers for the failure itself — a 503 while the database is away — and no
    exception escapes. The handler leaves the error on the request's state, and the request's
    one line carries it as it carries an exception."""
    client, sink = served
    assert client.get("/api/v1/away").status_code == 503

    (line,) = assert_all_beside_the_standard(sink.getvalue(), SERVICE)
    assert line["message"] == "request failed"
    assert (line["level"], line["route"], line["status"]) == ("error", "/api/v1/away", 503)
    assert (line["exception_type"], line["exception_message"]) == ("Away", "the database is away")
    assert line["exception_stacktrace"].endswith("Away: the database is away")


def test_a_requests_time_is_written_in_milliseconds(
    served: tuple[TestClient, io.StringIO],
) -> None:
    client, sink = served
    assert client.get("/api/v1/slow").status_code == 200

    line = one_line(read(sink.getvalue()), "request answered")
    # Twenty milliseconds of handling, and no less: the time is in milliseconds.
    assert line["duration_ms"] >= 20


def test_a_request_whose_answer_breaks_off_leaves_its_line_with_the_status_it_had_begun(
    served: tuple[TestClient, io.StringIO],
) -> None:
    """A streamed answer that fails after its first piece: the caller was answered
    200, and then cut short. The line says both — the status the answer began
    with, and what broke it."""
    client, sink = served
    answer = client.get("/api/v1/cut-short")
    assert (answer.status_code, answer.text) == (200, "first")

    (line,) = assert_all_beside_the_standard(sink.getvalue(), SERVICE)
    assert (line["message"], line["level"], line["route"], line["status"]) == (
        "request failed",
        "error",
        "/api/v1/cut-short",
        200,
    )
    assert (line["exception_type"], line["exception_message"]) == (
        "RuntimeError",
        "the stream broke",
    )


def test_the_method_is_named_as_the_metrics_name_it(served: tuple[TestClient, io.StringIO]) -> None:
    client, sink = served
    assert client.request("PROPFIND", "/api/v1/things/abc").status_code == 405

    line = one_line(read(sink.getvalue()), "request answered")
    assert (line["method"], line["status"]) == ("other", 405)


# --- the code is held to the standard ---


def test_no_line_of_the_service_escapes_the_standard() -> None:
    """Nothing under app/ prints, and no log call builds its message from values.

    A message is a fixed phrase and what varies is a field: that is what lets
    a field be recognised by its name, and keeps a value out of the one place
    no rule can read.
    """
    offences: list[str] = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        source = path.read_text()
        offences += offences_in(
            ast.parse(source, filename=str(path)), str(path.relative_to(ROOT)), source.splitlines()
        )
    assert offences == []


def test_the_rule_lets_through_what_it_declares_and_refuses_the_rest() -> None:
    declared = textwrap.dedent(
        """
        logger.info("a thing happened", extra={"thing_id": thing.id})
        logger.log(level, "a thing happened")
        logger.exception("the sweep failed")
        logger.warning("a call was refused", exc_info=error)
        LOG.debug("said")
        print_thing()
        future.exception()
        """
    ).strip()
    refused = textwrap.dedent(
        """
        logger.info(f"thing {thing.id} happened")
        logger.warning("thing %s happened", thing.id)
        logger.error(message)
        logger.info("a thing happened", thing.id)
        logger.debug("a thing happened", details=thing.id)
        print("started")
        """
    ).strip()

    lines = declared.splitlines()
    lines[-1] += " " + NOT_A_LOG_CALL
    assert offences_in(ast.parse(declared), "declared", lines) == []
    # Without saying so, it is taken for what it is named.
    (taken,) = offences_in(ast.parse(declared), "declared", declared.splitlines())
    assert "future.exception()" in taken
    assert len(offences_in(ast.parse(refused), "refused")) == 6


def test_no_field_is_named_after_the_record_or_the_envelope() -> None:
    """What the logging module and the formatter refuse: a field the line already has."""
    record_attributes = set(vars(logging.LogRecord("a", 0, "b", 0, "c", None, None))) | {
        "message",
        "asctime",
    }
    for name in record_attributes | set(ENVELOPE):
        line = f'logger.info("a thing happened", extra={{"{name}": 1}})'
        assert offences_in(ast.parse(line), "line") == [
            f"line:1: logger.info('a thing happened', extra={{'{name}': 1}})"
        ]


def test_no_field_named_after_the_line_is_written_in_the_code() -> None:
    for name in sorted(TAKEN):
        line = f'logger.info("a thing happened", extra={{"{name}": 1}})'
        assert len(offences_in(ast.parse(line), "line")) == 1, name
    assert (
        offences_in(ast.parse('logger.info("a thing happened", extra={"request_id": 1})'), "line")
        == []
    )


# --- the server ---

THE_SERVER = '''
"""A service the size of a test, served by uvicorn as the platform serves the real ones."""
import contextvars
import json
import logging
import sys
import threading
import time
import urllib.error
import urllib.request

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from app.infrastructure.logging import configure_logging
from app.presentation.middleware import RequestLoggingMiddleware

PORT, SAID, LOG_LEVEL = int(sys.argv[1]), sys.argv[2], sys.argv[3]
AN_ID = "trace-12345678"
current = contextvars.ContextVar("request_id", default=None)
ASKING = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Away(Exception):
    """What a lost database raises, as a handler of the service's sees it."""


class WithRequestId(BaseHTTPMiddleware):
    """What a service does around its requests: an id on the request's state, on the context and on the answer."""

    async def dispatch(self, request, call_next):
        request_id = request.headers.get("x-request-id") or "minted-0001"
        request.state.request_id = request_id
        token = current.set(request_id)
        try:
            response = await call_next(request)
        finally:
            current.reset(token)
        response.headers["X-Request-ID"] = request_id
        return response


def answered_for(request, error):
    """What a handler does when it answers for a failure: leaves the error for the request's line."""
    request.state.failure = error
    return JSONResponse({"detail": "try again later"}, status_code=503)


def create_app():
    """The application object, built as the platform's are: after the server set up its loggers."""
    configure_logging("__SERVICE__", request_id=current.get)
    application = FastAPI()
    application.add_middleware(WithRequestId)
    application.add_middleware(RequestLoggingMiddleware)

    @application.get("/api/v1/things/{thing_id}")
    def read(thing_id):
        logging.getLogger("app.thing").info("a thing was read", extra={"thing_id": thing_id})
        return {"thing_id": thing_id}

    @application.get("/refused")
    def refused():
        raise HTTPException(status_code=409, detail="refused")

    @application.get("/broken")
    def broken():
        raise RuntimeError("a bug in the service")

    @application.get("/away")
    def away():
        raise Away("the database is away")

    @application.get("/api/v1/calls")
    def calls():
        # What one request writes from three places: the service, a library, the HTTP client.
        logging.getLogger("app.thing").info("a call was made")
        logging.getLogger("somelib").info("a library's own line")
        httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200))
        ).get("http://sibling.test/api/v1/me")
        return {"called": True}

    application.add_exception_handler(Away, answered_for)
    return application


def ask(path, request_id=None):
    asking = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
    if request_id is not None:
        asking.add_header("X-Request-ID", request_id)
    try:
        with ASKING.open(asking, timeout=10) as answer:
            return answer.status, answer.headers.get("X-Request-ID")
    except urllib.error.HTTPError as refusal:
        return refusal.code, refusal.headers.get("X-Request-ID")


def drive(server):
    """Ask what the test wants answered once the server is up, then stop it."""
    deadline = time.time() + 30
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    said = []
    if server.started:
        said = [
            ask("/api/v1/things/abc", AN_ID),
            ask("/refused"),
            ask("/broken"),
            ask("/away"),
            ask("/nothing-here/secret-account-number"),
            ask("/api/v1/calls"),
        ]
    with open(SAID, "w") as keeping:
        json.dump(said, keeping)
    server.should_exit = True
    server.force_exit = not server.started


server = uvicorn.Server(
    uvicorn.Config(
        "__main__:create_app",
        factory=True,
        host="127.0.0.1",
        port=PORT,
        # As started each time: once at info, as the platform starts it, and once told
        # to keep quiet. The level of its own lines is the service's to set, not the flag's.
        log_level=LOG_LEVEL,
        access_log=True,
        timeout_graceful_shutdown=5,
    )
)
threading.Thread(target=drive, args=(server,), daemon=True).start()
server.run()
'''


@pytest.mark.parametrize("started_at", ["info", "warning"])
def test_what_the_server_adds_is_of_the_same_shape_and_no_failure_is_written_twice(
    tmp_path: Path, started_at: str
) -> None:
    """The server's own lines go through the service's handler, at the level the service gives
    them; its access log is off; a failure is written once; and only the service's own is heard
    at info."""
    said = tmp_path / "said.json"
    run = subprocess.run(
        [
            sys.executable,
            "-c",
            THE_SERVER.replace("__SERVICE__", SERVICE),
            str(a_free_port()),
            str(said),
            started_at,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert run.returncode == 0, run.stderr[-3000:]
    assert run.stderr == ""  # nothing of the service or of the server reaches the other stream
    assert json.loads(said.read_text()) == [
        [200, AN_ID],
        [409, "minted-0001"],
        [500, None],
        [503, "minted-0001"],
        [404, "minted-0001"],
        [200, "minted-0001"],
    ]
    lines = assert_all_beside_the_standard(run.stdout, SERVICE)

    # The server's lines, from its first, are in the shape of the service's and at info,
    # whatever it was told; its access log is off.
    assert lines[0]["logger"] == "uvicorn.error"
    assert {line["level"] for line in lines if line["logger"] == "uvicorn.error"} == {"info"}
    assert lines[0]["message"].startswith("Started server process")
    assert one_line(lines, "Application startup complete.")["logger"] == "uvicorn.error"
    assert not any(line["logger"] == "uvicorn.access" for line in lines)

    # What the route wrote while serving the request carries the id the caller gave.
    inside = one_line(lines, "a thing was read")
    assert (inside[REQUEST_ID], inside["thing_id"]) == (AN_ID, "abc")
    answered = lines_of(lines, "request answered")
    assert [(line["route"], line["status"], line["level"]) for line in answered] == [
        ("/api/v1/things/{thing_id}", 200, "info"),
        ("/refused", 409, "warning"),
        ("unmatched", 404, "warning"),
        ("/api/v1/calls", 200, "info"),
    ]
    assert "secret-account-number" not in run.stdout

    # What is heard at info: the service's own — and neither a library's nor the HTTP
    # client's, whose line carries the whole address it was given.
    assert one_line(lines, "a call was made")["logger"] == "app.thing"
    assert not any(line["logger"] == "somelib" for line in lines)
    assert not any(line["logger"].startswith("httpx") for line in lines)
    assert "sibling.test" not in run.stdout

    # Each failure is written once, by the service, with which request it was.
    failed = lines_of(lines, "request failed")
    assert [(line["route"], line["status"], line[REQUEST_ID]) for line in failed] == [
        ("/broken", 500, "minted-0001"),
        ("/away", 503, "minted-0001"),
    ]
    assert failed[0]["exception_type"] == "RuntimeError"
    assert "a bug in the service" in failed[0]["exception_stacktrace"]
    assert failed[1]["exception_type"] == "Away"
    # The one that escaped is the server's to report too: it is not written a second time.
    assert not any("Exception in ASGI application" in line["message"] for line in lines)
    assert [line["level"] for line in lines].count("error") == 2
