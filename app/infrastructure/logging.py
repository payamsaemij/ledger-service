"""Where the service's log lines go, and what each of them looks like.

The service writes one JSON object per line to its standard output: that is
the platform's log (banking-observability, ``docs/standards/logging.md``).
Every record the process makes goes through one handler — the service's own,
the libraries' and the server's — so that no line reaches the log collector
in another shape.

Every line carries ``timestamp``, ``level``, ``service_name``, ``logger`` and
``message``. A line written while a request is being served carries its
``request_id`` too, wherever in the service it was written. What else is
there are the event's own fields. A message is a fixed phrase and what varies
is a field, so a field that holds what the service must not write — a
password, a token — is known by its name, and left out.

A line written while a span is open carries the trace's ``trace_id`` and the
span's own ``span_id``, right after the request's. They are read from
OpenTelemetry's API, where it is installed and a span is open: with neither, a
line carries neither id.

Nothing here may raise into what logged it: a line that cannot be written is
replaced by one that says so.

Two families of loggers are throttled. The Kafka client reports every attempt
to reach its broker in several lines — a connection refused is two errors
and a warning, a few times a second — and nothing of ours would be readable
behind it while a broker is away. Its first line always goes through (it
says why), then at most one every few seconds. OpenTelemetry's exporter is
held the same way, while the Collector its spans are sent to is away.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sys
import time
import traceback
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from datetime import time as time_of_day
from decimal import Decimal
from enum import Enum
from typing import Any, TextIO
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

#: The levels, as a line names them.
LEVELS = ("debug", "info", "warning", "error", "critical")

#: The five fields every line has, in this order. No field of an event takes their place.
ENVELOPE = ("timestamp", "level", "service_name", "logger", "message")

#: The field that names the request a line belongs to. It is in every line
#: written while a request is being served, and in no other.
REQUEST_ID = "request_id"

#: The two fields that join a line to its trace: the trace's id and the id of
#: the span open where the line is written, as W3C names them. They are on
#: every line written while a span is open, and on no other, after the
#: request's id; and they come from the span, and from nowhere else.
TRACE_ID = "trace_id"
SPAN_ID = "span_id"

#: The three ids of a line, each the line's own and never an event's field.
THE_IDS = (REQUEST_ID, TRACE_ID, SPAN_ID)

#: What stands in for a value the service must not write.
REDACTED = "[redacted]"

#: The words a field's name must not hold: under one of them a secret, a
#: credential or a card's number is kept. A field whose name holds any of
#: them — ``password``, ``refreshToken``, ``X-Service-Token`` — is written as
#: ``[redacted]`` whatever it holds. Name such a field otherwise.
SENSITIVE = frozenset(
    {
        "api_key",
        "authorization",
        "card_number",
        "cookie",
        "credential",
        "cvv",
        "cvv2",
        "cvc",
        "iban",
        "jwt",
        "otp",
        "pan",
        "passcode",
        "passwd",
        "passphrase",
        "password",
        "pin",
        "private_key",
        "secret",
        "secret_key",
        "session_key",
        "token",
    }
)

#: No text longer than this is written whole: a line is kept small enough to
#: reach the collector as one.
TEXT_LIMIT = 8_192

#: Seconds between two lines of the Kafka client.
KAFKA_LINES_EVERY_SECONDS = 5.0

#: Seconds between two lines of OpenTelemetry's exporter, while the Collector
#: its spans are sent to is away: one batch is tried every five seconds.
OTEL_LINES_EVERY_SECONDS = 5.0

#: The line uvicorn writes when a request ends in an exception.
_SERVER_FAILURE = "Exception in ASGI application"

#: What marks an exception whose failure the service has written already.
_WRITTEN = "_written_by_the_service"

#: What is the record's own and not a field of the event: what the logging
#: module puts on every record, what a formatter may add, and uvicorn's
#: coloured twin of its message.
_RECORD_OWN = frozenset(vars(logging.LogRecord("a", 0, "b", 0, "c", None, None))) | {
    "asctime",
    "color_message",
    "message",
}

#: What follows an error's text in a traceback: the end of the traceback,
#: or the next exception of the chain.
_ENDS_AN_ERROR = re.compile(r"(?:$|Traceback \(|The above exception|During handling of)")

_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_WORDS = re.compile(r"[^a-z0-9]+")


def is_sensitive(name: object) -> bool:
    """Whether a field's name says it holds what the service must not write.

    The name is read as words — ``X-Service-Token`` and ``refreshToken`` are
    three and two — and any run of them counts: ``password``, ``api_key``,
    ``user_api_key``. A plural is the singular.
    """
    if not isinstance(name, str):
        return False
    words = [word.rstrip("s") for word in _WORDS.split(_CAMEL.sub(r"\1_\2", name).lower()) if word]
    return any(
        "_".join(words[first:last]) in SENSITIVE
        for first in range(len(words))
        for last in range(first + 1, len(words) + 1)
    )


def failure_written(error: BaseException) -> None:
    """Say that the service has written the line of this failure.

    The server then keeps back its own line about the same exception
    (``NotRepeated``).
    """
    try:
        setattr(error, _WRITTEN, True)
    except AttributeError:
        pass  # an exception that takes no attribute: the server's line stays


class JsonFormatter(logging.Formatter):
    """One line: the five fields, the request's id, the event's own fields, and what an exception said."""

    def __init__(self, service: str) -> None:
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        try:
            return _dump(_plain(_without_secrets(_line_of(record, self._service))))
        except Exception as error:  # noqa: BLE001 - a line of log never raises into what logged it
            return _dump(
                {
                    "timestamp": _timestamp(time.time()),
                    "level": str(record.levelname).lower(),
                    "service_name": self._service,
                    "logger": str(record.name),
                    "message": "a log line could not be written",
                    "cause": type(error).__name__,
                }
            )


class InRequest(logging.Filter):
    """Puts the id of the request being served on every line written while it is."""

    def __init__(self, request_id: Callable[[], str | None]) -> None:
        super().__init__()
        self._request_id = request_id

    def filter(self, record: logging.LogRecord) -> bool:
        if REQUEST_ID not in vars(record):
            try:
                current = self._request_id()
            except Exception:  # noqa: BLE001 - nothing of the log raises into what logged
                current = None
            if current is not None:
                setattr(record, REQUEST_ID, current)
        return True


def span_open() -> tuple[str, str] | None:
    """The span open where this is asked: its trace's id and its own, as W3C writes them.

    Read through OpenTelemetry's API, and only where it is installed: without
    it a line carries neither id, as it carries neither where no span is open.
    """
    try:
        from opentelemetry import trace
    except ImportError:
        return None
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None
    return f"{context.trace_id:032x}", f"{context.span_id:016x}"


class InSpan(logging.Filter):
    """Puts the two ids of the span open on every line written while it is."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            open_ = span_open()
        except Exception:  # noqa: BLE001 - nothing of the log raises into what logged
            open_ = None
        if open_ is not None:
            setattr(record, TRACE_ID, open_[0])
            setattr(record, SPAN_ID, open_[1])
        return True


class Throttled(logging.Filter):
    """Passes every record, except that loggers named ``prefix``… get one line every ``seconds``.

    The first line always goes through; a line refused is not kept for later.
    """

    def __init__(
        self, prefix: str, seconds: float, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        super().__init__()
        self._prefix = prefix
        self._seconds = seconds
        self._clock = clock
        self._last: float | None = None

    def filter(self, record: logging.LogRecord) -> bool:
        if not record.name.startswith(self._prefix):
            return True
        now = self._clock()
        if self._last is not None and now - self._last < self._seconds:
            return False
        self._last = now
        return True


class NotRepeated(logging.Filter):
    """Keeps back the server's own line about a failure the service has written.

    uvicorn writes ``Exception in ASGI application`` with the traceback once a
    request has ended in an exception — after the service wrote that failure
    in the request's line, which also says which request it was. The line is
    kept back for that exception alone, the very one the service wrote: a
    failure that did not pass through the service's middleware is the
    server's to report, and is written.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.error" and record.getMessage().strip() == _SERVER_FAILURE:
            error = record.exc_info[1] if record.exc_info else None
            return not getattr(error, _WRITTEN, False)
        return True


def the_log_handler(
    service: str,
    *,
    request_id: Callable[[], str | None],
    stream: TextIO | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> logging.Handler:
    """The service's lines to its standard output: each one object of the standard, no flood from a client that floods, and no failure written twice."""
    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    # In this order: a line that is held back needs no request id.
    handler.addFilter(Throttled("kafka", KAFKA_LINES_EVERY_SECONDS, clock=clock))
    handler.addFilter(Throttled("opentelemetry", OTEL_LINES_EVERY_SECONDS, clock=clock))
    handler.addFilter(NotRepeated())
    handler.addFilter(InRequest(request_id))
    handler.addFilter(InSpan())
    return handler


def configure_logging(service: str, *, request_id: Callable[[], str | None]) -> None:
    """The service's lines as the standard says, from the moment this is called.

    Called once, as the application object is built. That is after the server
    has set up its own loggers, so they are brought into the same shape here:
    the server's own lines go through the service's handler, at the level the
    service gives them, and its access log is off, for the service writes the
    line of a request itself.

    It changes nothing where the root logger is configured already: a test
    runner collecting logs, or a host with logging of its own.
    """
    root = logging.getLogger()
    if root.handlers:
        return
    root.addHandler(the_log_handler(service, request_id=request_id))
    # The service's own work at INFO; a library's at WARNING and above.
    root.setLevel(logging.WARNING)
    logging.getLogger("app").setLevel(logging.INFO)
    # The server's own lines — that it started, that it stopped, what it saw of
    # the wire — are the service's to keep: at info, whatever flag started it.
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)
    # The HTTP client writes a line for every request it makes, with the whole
    # address it was given. The service writes its own line of each call.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").disabled = True
    for name in ("uvicorn", "uvicorn.error"):
        server = logging.getLogger(name)
        server.handlers.clear()
        server.propagate = True


def _line_of(record: logging.LogRecord, service: str) -> dict[str, Any]:
    line: dict[str, Any] = {
        "timestamp": _timestamp(record.created),
        "level": record.levelname.lower(),
        "service_name": service,
        "logger": record.name,
        "message": record.getMessage(),
    }
    attributes = vars(record)
    if REQUEST_ID in attributes:
        line[REQUEST_ID] = attributes[REQUEST_ID]
    for name in (TRACE_ID, SPAN_ID):
        if name in attributes:
            line[name] = attributes[name]
    for name, value in attributes.items():
        if name not in _RECORD_OWN and name not in ENVELOPE and name not in THE_IDS:
            line[name] = value
    if record.exc_info:
        line.update(_exception_of(record))
    return line


def _exception_of(record: logging.LogRecord) -> dict[str, str]:
    """What an exception is written as: its type and its message — and, at ``error`` and above, its traceback."""
    kind, error, _ = record.exc_info
    fields = {"exception_type": kind.__name__, "exception_message": _said(error)}
    if record.levelno >= logging.ERROR:
        fields["exception_stacktrace"] = _stacktrace_of(record)
    return fields


def _said(error: BaseException) -> str:
    """An exception's message: its first line where it is the database's, for the lines after it say what it carried."""
    said = str(error)
    return said.partition("\n")[0] if isinstance(error, SQLAlchemyError) else said


def _stacktrace_of(record: logging.LogRecord) -> str:
    """The traceback as Python writes it, without what a failed statement carried.

    A database error's text goes on after its first line: its statement, the
    values bound to it, and the database's own detail of the row it refused —
    and the database's error under it ends with the same detail. None of them
    is written: no account, amount or id goes to the log with a failed
    statement. The first line of each stays: what was said.
    """
    heads = _database_error_heads(record.exc_info[1])
    kept: list[str] = []
    inside_database_error = False
    for line in "".join(traceback.format_exception(*record.exc_info)).splitlines():
        if line in heads:
            inside_database_error = True
        elif inside_database_error and not _ENDS_AN_ERROR.match(line):
            continue
        else:
            inside_database_error = False
        kept.append(line)
    return "\n".join(kept)


def _database_error_heads(error: BaseException | None) -> frozenset[str]:
    """How each database error in an exception's chain, and the database's own error under it, begins in a traceback."""
    heads: set[str] = set()
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, SQLAlchemyError):
            heads.add(_head(error))
            if error.__cause__ is not None:
                heads.add(_head(error.__cause__))
        error = error.__cause__ if error.__cause__ is not None else error.__context__
    return frozenset(heads)


def _head(error: BaseException) -> str:
    """The first line a traceback gives an exception: its type and the first line of what it said."""
    kind = type(error)
    named = (
        kind.__qualname__
        if kind.__module__ == "builtins"
        else f"{kind.__module__}.{kind.__qualname__}"
    )
    return f"{named}: {str(error).partition(chr(10))[0]}"


def _timestamp(seconds: float) -> str:
    """RFC 3339, UTC, to the millisecond: ``2026-12-07T01:02:03.456Z``."""
    moment = datetime.fromtimestamp(seconds, UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _without_secrets(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: REDACTED if is_sensitive(key) else _without_secrets(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_without_secrets(item) for item in value]
    return value


def _plain(value: Any) -> Any:
    """What a value is written as.

    Text, a number, a boolean, nothing, an id, a time, a decimal and a
    status (an enum's value) are written as themselves; a container is gone
    through. Anything else is its class's name: an object is never taken
    apart, for what it holds is not the log's to say.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return _cut(value) if isinstance(value, str) else value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, datetime):
        # As the line's own time is: a naive one is taken to be UTC.
        return _timestamp((value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp())
    if isinstance(value, (UUID, date, time_of_day)):
        return _cut(str(value) if isinstance(value, UUID) else value.isoformat())
    if isinstance(value, Decimal):
        return _cut(str(value))
    if isinstance(value, Enum):
        return _plain(value.value)
    if isinstance(value, (bytes, bytearray)):
        return _cut(value.decode("utf-8", errors="replace"))
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(item) for item in value]
    return type(value).__name__


def _cut(text: str) -> str:
    return text if len(text) <= TEXT_LIMIT else f"{text[:TEXT_LIMIT]} [truncated]"


def _dump(line: Any) -> str:
    """One line, in ASCII: whatever the stream's encoding, it is written as it was made."""
    return json.dumps(line, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
