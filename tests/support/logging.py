"""Read what a service logs, as the logging standard lists it.

The same file is in every service: it is how what a service writes is held to
the standard (banking-observability, ``docs/standards/logging.md``).
"""

import io
import json
import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from app.infrastructure.logging import (
    ENVELOPE,
    LEVELS,
    REDACTED,
    REQUEST_ID,
    SPAN_ID,
    TRACE_ID,
    is_sensitive,
    the_log_handler,
)

#: ``2026-12-07T01:02:03.456Z``: RFC 3339, UTC, to the millisecond.
TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
#: A field's name: lower-case words joined by underscores.
FIELD = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
#: A trace's id and a span's, as W3C writes them: sixteen bytes and eight, in hex.
W3C_TRACE_ID = re.compile(r"^[0-9a-f]{32}$")
W3C_SPAN_ID = re.compile(r"^[0-9a-f]{16}$")
#: What a line begins with, in this order: the fields of every line, and what
#: joins it to a request and to a trace. The event's fields follow.
HEAD = (*ENVELOPE, REQUEST_ID, TRACE_ID, SPAN_ID)


def read(output: str) -> list[dict[str, Any]]:
    """Every line of what was written, as the object it holds. A line that is not one is refused."""
    lines = output.splitlines()
    assert all(line and line == line.strip() for line in lines), "an empty line in the log"
    return [json.loads(line) for line in lines]


def lines_of(lines: list[dict[str, Any]], message: str) -> list[dict[str, Any]]:
    """The lines of one message."""
    return [line for line in lines if line["message"] == message]


def one_line(lines: list[dict[str, Any]], message: str) -> dict[str, Any]:
    """The one line of a message; refused when there is not exactly one."""
    found = lines_of(lines, message)
    assert len(found) == 1, f"{len(found)} lines say {message!r}, not one"
    return found[0]


def _as_w3c(value: object, shape: re.Pattern[str]) -> bool:
    return isinstance(value, str) and shape.fullmatch(value) is not None


def assert_beside_the_standard(line: dict[str, Any], service: str) -> None:
    """The five fields are there and right, and in their place are the ids that join the line;
    every field is named as a field is, and no secret is written.
    """
    missing = sorted(set(ENVELOPE) - set(line))
    assert not missing, f"the line lacks {missing}: {line}"
    own = [name for name in HEAD if name in line]
    assert list(line)[: len(own)] == own, f"the line's own fields are out of their order: {list(line)}"
    if TRACE_ID in line:
        assert _as_w3c(line[TRACE_ID], W3C_TRACE_ID), (
            f"trace_id is not as W3C writes one: {line[TRACE_ID]!r}"
        )
    if SPAN_ID in line:
        assert TRACE_ID in line, "a line carries a span of no trace"
        assert _as_w3c(line[SPAN_ID], W3C_SPAN_ID), (
            f"span_id is not as W3C writes one: {line[SPAN_ID]!r}"
        )
    assert TIMESTAMP.fullmatch(line["timestamp"]), line["timestamp"]
    assert line["level"] in LEVELS, line["level"]
    assert line["service_name"] == service, line["service_name"]
    assert isinstance(line["logger"], str) and line["logger"], line["logger"]
    assert isinstance(line["message"], str) and line["message"], line["message"]
    if line["logger"].startswith("app."):
        assert "\n" not in line["message"], "a message of the service's own carries a line break"
    unnamed = sorted(name for name in line if name != REQUEST_ID and not FIELD.fullmatch(name))
    assert not unnamed, f"not named as a field is: {unnamed}"
    for name, value in line.items():
        if is_sensitive(name):
            assert value == REDACTED, f"{name} is written as it was"


def assert_all_beside_the_standard(output: str, service: str) -> list[dict[str, Any]]:
    """Every line of what was written passes the rule; the lines are given back, as objects."""
    lines = read(output)
    for line in lines:
        assert_beside_the_standard(line, service)
    return lines


@contextmanager
def hearing(service: str, request_id: Callable[[], str | None]) -> Iterator[io.StringIO]:
    """What the service writes while the block runs: its own handler on the root logger, to a string.

    The service's own logger hears its ``INFO`` for the block — as it does
    when the service runs — and is set back after.
    """
    sink = io.StringIO()
    handler = the_log_handler(service, request_id=request_id, stream=sink)
    own = logging.getLogger("app")
    level = own.level
    own.setLevel(logging.INFO)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield sink
    finally:
        root.removeHandler(handler)
        own.setLevel(level)
        handler.close()
