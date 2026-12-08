"""The service's tracing: the spans OpenTelemetry makes of its work, and where they go.

Two spans are made, both by the service itself and none by a library:

- one for each request, by the middleware in ``app.presentation.middleware`` —
  the outermost, so that the request's line is written inside it and carries
  the trace's id and the span's;
- one for each statement the engine executes inside a span that is open — a
  request's. A statement made outside every span, by a periodic pass or at
  start-up, has none: it would be a span of a trace of its own, named by a
  verb and nothing else.

What is on a span is the platform's traces standard (banking-observability,
``docs/standards/traces.md``): whose it is, as its resource; and never a value
of the request — not its path as sent, its query, a header or a body — nor the
text of a statement, nor what it was given, nor an exception's message.

No span is made until ``OTEL_EXPORTER_OTLP_ENDPOINT`` says where they go. They
are sent in batches, every five seconds and at shutdown, to the Collector over
OTLP/HTTP. A collector that is away costs nothing but a line: the exporter's
own complaints are held back by ``app.infrastructure.logging``, as the Kafka
client's are.

Nothing here may raise into a request or a statement: telemetry must never be
able to break a service.

The provider is the application's own and never the process's global one. What
FastAPI has of OpenTelemetry of its own reads the global one, and is switched
off in ``app.main`` besides: it would put the request's path and query on
every span.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from sqlalchemy import Engine, event

from app.infrastructure.instrumentation import OTHER, kind_of
from app.infrastructure.logging import span_open

logger = logging.getLogger(__name__)

#: What every span of the service says of its maker, as its resource: its
#: name across the platform — by Compose, by Prometheus and in its log — the
#: version of its code, and where it runs.
NAME = "service.name"
VERSION = "service.version"
ENVIRONMENT = "deployment.environment.name"

#: What a request's span says of it: by which method it came, by which route
#: the service declares it — never the path that was sent — with which status
#: it was answered, over which scheme, and, when it failed, by the type of
#: what failed: an exception's class, and never its message.
METHOD = "http.request.method"
ROUTE = "http.route"
STATUS_CODE = "http.response.status_code"
SCHEME = "url.scheme"
ERROR_TYPE = "error.type"

#: What a statement's span says of it: through which system, doing what, and
#: in which database. The statement itself and what it was given are never on
#: a span.
SYSTEM = "db.system.name"
OPERATION = "db.operation.name"
NAMESPACE = "db.namespace"

#: How long one export may take, its retries included. It bounds a shutdown
#: too, where what is left is sent.
EXPORT_SECONDS = 2.0

#: The name of a statement's span whose first word is none of the known verbs:
#: no other word of a statement is taken for a name.
UNNAMED = "STATEMENT"


def operation_of(statement: object) -> str:
    """The name of a statement's span: its verb in upper case — ``SELECT`` — and ``STATEMENT`` for any other.

    The first word alone is read, as the metrics read it, and never the statement.
    """
    kind = kind_of(statement)
    return UNNAMED if kind == OTHER else kind.upper()


def _safely(hear: Callable[..., None]) -> Callable[..., None]:
    """A listener that lets nothing reach its statement. A failure is logged once, then no more."""

    @functools.wraps(hear)
    def hearing(self: Tracing, *arguments: Any) -> None:
        try:
            hear(self, *arguments)
        except Exception:
            if self._failure_logged:
                return
            self._failure_logged = True
            logger.exception("the tracing failed; its spans may be incomplete")

    return hearing


def _span_of(context: Any) -> Any:
    """The span a statement's context holds, if it holds one."""
    return getattr(context, "trace_span", None)


class Tracing:
    """The provider of an application's spans, and its tracer — or none, where no endpoint says where they go."""

    def __init__(
        self, service: str, *, endpoint: str | None, version: str, environment: str
    ) -> None:
        self.provider: TracerProvider | None = None
        self.tracer: trace.Tracer | None = None
        self._failure_logged = False
        if endpoint is None:
            return
        self.provider = TracerProvider(
            resource=Resource.create({NAME: service, VERSION: version, ENVIRONMENT: environment})
        )
        exporter = OTLPSpanExporter(
            endpoint=f"{endpoint.rstrip('/')}/v1/traces", timeout=EXPORT_SECONDS
        )
        self.provider.add_span_processor(BatchSpanProcessor(exporter))
        self.tracer = self.provider.get_tracer(__name__)

    def watch_database(self, engine: Engine) -> None:
        """Make a span of each statement ``engine`` executes from now on, inside a span that is open.

        Called again for the same engine, it adds nothing: the engine's events
        take a listener once. Where no span is made, it adds none at all.
        """
        if self.tracer is None:
            return
        event.listen(engine, "before_cursor_execute", self._statement_began)
        event.listen(engine, "after_cursor_execute", self._statement_ended)
        event.listen(engine, "handle_error", self._statement_failed)

    def stop(self) -> None:
        """Send what has not been sent yet, and stop the exporter. Called once, at shutdown."""
        if self.provider is None:
            return
        try:
            self.provider.shutdown()
        except Exception:  # noqa: BLE001 - telemetry must never break a shutdown
            logger.exception("the tracing could not be stopped; some spans may be lost")

    @_safely
    def _statement_began(
        self, connection, _cursor, statement, _parameters, context, _executemany
    ) -> None:
        # Nothing names a statement made outside every span but its own verb.
        if span_open() is None:
            return
        operation = operation_of(statement)
        context.trace_span = self.tracer.start_span(
            operation,
            kind=trace.SpanKind.CLIENT,
            attributes={
                SYSTEM: connection.dialect.name,
                OPERATION: operation,
                NAMESPACE: connection.engine.url.database,
            },
            record_exception=False,
            set_status_on_exception=False,
        )
        context.trace_token = otel_context.attach(trace.set_span_in_context(context.trace_span))

    @_safely
    def _statement_ended(
        self, _connection, _cursor, _statement, _parameters, context, _executemany
    ) -> None:
        if _span_of(context) is not None:
            otel_context.detach(context.trace_token)
            context.trace_span.end()

    @_safely
    def _statement_failed(self, context) -> None:
        """A statement that raised: its span is an error, named by the type of what raised.

        Never by its message: a database error's holds the statement and its values.
        """
        held = context.execution_context
        if _span_of(held) is None:
            return
        otel_context.detach(held.trace_token)
        held.trace_span.set_attribute(ERROR_TYPE, type(context.original_exception).__name__)
        held.trace_span.set_status(trace.StatusCode.ERROR)
        held.trace_span.end()
