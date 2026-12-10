"""What the tests of tracing share. The same file is in every service.

Spans kept in memory, a Collector of the test's own, and the rule every span
of the service is held to. A span is read with what joined it to another
service's: its parent, and the trace state it came with.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.infrastructure.tracing import (
    ENVIRONMENT,
    ERROR_TYPE,
    MESSAGING_DESTINATION,
    MESSAGING_OPERATION,
    MESSAGING_SYSTEM,
    METHOD,
    NAME,
    NAMESPACE,
    OPERATION,
    PEER_SERVICE,
    ROUTE,
    SCHEME,
    STATUS_CODE,
    SYSTEM,
    VERSION,
    Tracing,
    the_provider,
)

SERVICE = "the-service"

#: Every attribute a span of the service may carry: the traces standard's
#: list, and nothing beside it.
ON_A_SPAN = frozenset(
    {
        METHOD,
        ROUTE,
        STATUS_CODE,
        SCHEME,
        ERROR_TYPE,
        PEER_SERVICE,
        SYSTEM,
        OPERATION,
        NAMESPACE,
        MESSAGING_SYSTEM,
        MESSAGING_DESTINATION,
        MESSAGING_OPERATION,
    }
)

#: Every attribute of the resource of the service's spans: whose they are, and
#: what the SDK says of itself.
ON_THE_RESOURCE = frozenset(
    {
        NAME,
        VERSION,
        ENVIRONMENT,
        "service.instance.id",
        "telemetry.sdk.language",
        "telemetry.sdk.name",
        "telemetry.sdk.version",
    }
)

#: A span's kind and its status as they travel on the wire (OTLP's own
#: trace.proto). The SDK's numbers for the kinds are one less than these, and
#: what is read in memory is read in these, so that both read alike.
INTERNAL, SERVER, CLIENT, PRODUCER, CONSUMER = 1, 2, 3, 4, 5
UNSET, ERROR = 0, 2

#: What is sent to the Collector, and how.
TRACES = "/v1/traces"
PROTOBUF = "application/x-protobuf"


class Kept:
    """A ``Tracing`` of the test's own, whose spans are kept in memory the moment they end."""

    def __init__(self) -> None:
        self.tracing = Tracing(SERVICE, endpoint=None, version="0.1.0-test", environment="test")
        self.exporter = InMemorySpanExporter()
        self.tracing.provider = the_provider(SERVICE, version="0.1.0-test", environment="test")
        self.tracing.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracing.tracer = self.tracing.provider.get_tracer("kept")

    @property
    def spans(self) -> list[dict[str, Any]]:
        """Every span that ended, in the order they ended: a child before its parent."""
        return [as_read(span) for span in self.exporter.get_finished_spans()]


def the_span(spans: list[dict[str, Any]], name: str) -> dict[str, Any]:
    """The one span of ``spans`` that is called ``name``, when there is exactly one."""
    named = [span for span in spans if span["name"] == name]
    assert len(named) == 1, [span["name"] for span in spans]
    return named[0]


def as_read(span: ReadableSpan) -> dict[str, Any]:
    """A span as what is sent is read: its ids, its name, its kind, its attributes and its status."""
    return {
        "trace_id": f"{span.context.trace_id:032x}",
        "span_id": f"{span.context.span_id:016x}",
        "parent_span_id": f"{span.parent.span_id:016x}" if span.parent is not None else "",
        "name": span.name,
        "kind": span.kind.value + 1,
        "attributes": dict(span.attributes),
        "status": span.status.status_code.value,
        "description": span.status.description or None,
        "events": len(span.events),
        "trace_state": span.context.trace_state.to_header(),
    }


class _Receiving(BaseHTTPRequestHandler):
    """The Collector's side of OTLP over HTTP: it takes a batch, and answers with nothing."""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.server.requests.append((self.path, self.headers.get("Content-Type"), self.rfile.read(length)))  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, _format: str, *_arguments: Any) -> None:
        """Says nothing: the test's server is no service of the platform."""


class ACollector:
    """What the Collector is to a service: OTLP over HTTP, at an address of this process.

    Keeps what was sent to it, as it came.
    """

    def __init__(self) -> None:
        self._server = HTTPServer(("127.0.0.1", 0), _Receiving)
        self.requests: list[tuple[str, str | None, bytes]] = []
        self._server.requests = self.requests  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        """Its address, as a service is given it."""
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@contextmanager
def a_collector() -> Iterator[ACollector]:
    collector = ACollector()
    try:
        yield collector
    finally:
        collector.close()


def as_sent(collector: ACollector) -> list[dict[str, Any]]:
    """What reached the Collector: every span as it was sent, with whose it was.

    Nothing else may be sent to it, and in nothing but OTLP over HTTP.
    """
    sent: list[dict[str, Any]] = []
    for path, content_type, body in collector.requests:
        assert (path, content_type) == (TRACES, PROTOBUF)
        request = ExportTraceServiceRequest.FromString(body)
        for held in request.resource_spans:
            whose = _attributes(held.resource)
            for scoped in held.scope_spans:
                for span in scoped.spans:
                    sent.append(
                        {
                            "service": whose.get(NAME),
                            "resource": whose,
                            "trace_id": span.trace_id.hex(),
                            "span_id": span.span_id.hex(),
                            "parent_span_id": span.parent_span_id.hex(),
                            "name": span.name,
                            "kind": span.kind,
                            "attributes": _attributes(span),
                            "status": span.status.code,
                            "description": span.status.message or None,
                            "events": len(span.events),
                            "trace_state": span.trace_state,
                        }
                    )
    return sent


def assert_beside_the_standard(spans: Iterable[dict[str, Any]]) -> None:
    """Hold every span to the traces standard.

    No attribute but the standard's. No event: an exception's message and its
    traceback travel as events. A status's description is the name of a type
    and nothing else, for a message may hold a statement and its values.
    """
    for span in spans:
        beyond = set(span["attributes"]) - ON_A_SPAN
        assert not beyond, (span["name"], beyond)
        assert span["events"] == 0, (span["name"], span["events"])
        description = span["description"]
        assert description is None or description.isidentifier(), (span["name"], description)


def _attributes(held: Any) -> dict[str, Any]:
    return {pair.key: _value(pair.value) for pair in held.attributes}


def _value(value: Any) -> Any:
    """The one value an ``AnyValue`` holds."""
    which = value.WhichOneof("value")
    return None if which is None else getattr(value, which)
