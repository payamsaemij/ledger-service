"""The service's tracing: the spans OpenTelemetry makes of its work, where they go, and how the
trace of one service continues in another.

Five kinds of span are made, all by the service itself and none by a library:

- one for each request, by the middleware in ``app.presentation.middleware`` —
  the outermost, so that the request's line is written inside it and carries
  the trace's id and the span's. Where the request says which call caused it,
  the span is that call's child; where it says none, it is the root of a
  trace of the service's own;
- one for each call the service makes to another service, where a span is
  open when it is made — a request's, a message's. Its context is sent with
  the call, so that the callee's span is its child. A call made outside every
  span has none, as a statement made there has none;
- one for each message the service processes, around the whole of its
  handling and the current span inside it: the statements the handling makes
  and the lines it writes are under it. Its context is the one the service
  that published the message kept with the event, so that the message is
  processed in the trace of the request that caused it. A message that
  travelled with none is processed in a trace of its own;
- one for each record the service sends to Kafka, and one for each attempt
  of sending it: from before the record is sent until the broker acknowledged
  it or the send failed. It is under the span that was open when its event
  was recorded — the publisher's thread has none open — and the record
  carries this span's own context, so that the consumer's span is its child.
  An event recorded outside every span is sent with no span, and travels
  with no context;
- one for each statement the engine executes inside a span that is open. A
  statement made outside every span, by a periodic pass or at start-up, has
  none: it would be a span of a trace of its own, named by a verb and nothing
  else.

A context travels in ``traceparent`` alone, as W3C Trace Context writes it:
in a header of the call, and in a header of a Kafka record. Of the headers a
request comes with, ``traceparent`` alone is read. ``tracestate`` is neither
read nor written: nothing of the platform writes one, and what a caller would
put in it would be kept with every span of the trace. A caller may join a
request to its trace; it may not decide whether the request's span is made:
every span is recorded, whatever the flag in its header says.

What is on a span is the platform's traces standard (banking-observability,
``docs/standards/traces.md``): whose it is, as its resource; and never a value
of the request — not its path as sent, its query, a header or a body — nor the
text of a statement, nor what it was given, nor an exception's message.

No span is made until ``OTEL_EXPORTER_OTLP_ENDPOINT`` says where they go. They
are sent in batches, every five seconds and at shutdown, to the Collector over
OTLP/HTTP. A collector that is away costs nothing but a line: the exporter's
own complaints are held back by ``app.infrastructure.logging``, as the Kafka
client's are.

Nothing here may raise into a request, a call, a statement or a message's
handling: telemetry must never be able to break a service.

The provider is the application's own and never the process's global one. What
FastAPI has of OpenTelemetry of its own reads the global one, and is switched
off in ``app.main`` besides: it would put the request's path and query on
every span.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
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

#: What a call's span says of it, beside what a request's does: to which
#: service, by the name that service gives its own spans.
PEER_SERVICE = "peer.service"

#: What the span of a message says of it, as it is published and as it is
#: processed: through which system, to or from which topic, and what was done
#: with it. Which message it was is on no span, as a request is told apart by
#: its line and by no span.
MESSAGING_SYSTEM = "messaging.system"
MESSAGING_DESTINATION = "messaging.destination.name"
MESSAGING_OPERATION = "messaging.operation.name"
KAFKA = "kafka"
PUBLISH = "publish"
PROCESS = "process"

#: The one place a context travels in, as W3C Trace Context writes it: a
#: header of a call, and a header of a Kafka record. In it are a version, the
#: trace's id, the span's and the trace's flags — ids, and nothing a caller
#: wrote.
TRACE_PARENT = "traceparent"
#: The longest one as the platform writes it: two of the version, thirty-two
#: of the trace, sixteen of the span and two of the flags, with three dashes.
LONGEST_TRACE_PARENT = 2 + 1 + 32 + 1 + 16 + 1 + 2
_NAMED = TRACE_PARENT.encode()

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


def the_provider(service: str, *, version: str, environment: str) -> TracerProvider:
    """The provider of an application's spans: whose they are, and one that records every span.

    Every span is recorded, whatever a caller's ``traceparent`` says of
    sampling. Nothing is sampled on this platform, and the SDK's own default
    would follow the caller's flag: a request called with it unset would make
    no span, and its lines would name a trace that no store holds.
    """
    return TracerProvider(
        resource=Resource.create({NAME: service, VERSION: version, ENVIRONMENT: environment}),
        sampler=ALWAYS_ON,
    )


class TheCaller:
    """What is read of the headers a request came with: ``traceparent``, and nothing else.

    The headers are as ASGI holds them: a name and a value, both in bytes.
    Asked for anything but ``traceparent`` — ``tracestate``, which the
    propagator asks for once it has one — nothing is answered. One longer
    than the longest written is not handed to the SDK either: it would write
    a warning for every request that carried one.
    """

    def get(self, headers: Iterable[tuple[bytes, bytes]], key: str) -> list[str] | None:
        if key != TRACE_PARENT:
            return None
        for name, value in headers:
            if name.lower() == _NAMED:
                written = value.decode("latin-1")
                return None if len(written) > LONGEST_TRACE_PARENT else [written]
        return None


class TheCallee:
    """What is written into the headers a call is sent with: ``traceparent``, and nothing else."""

    def set(self, headers: dict[str, str], key: str, value: str) -> None:
        if key == TRACE_PARENT:
            headers[key] = value


_THE_CALLER, _THE_CALLEE = TheCaller(), TheCallee()
_PROPAGATOR = TraceContextTextMapPropagator()


def callers_span(headers: Iterable[tuple[bytes, bytes]]) -> Context:
    """The context a request's ``traceparent`` names: the span of the call that caused it.

    The headers are as ASGI holds them. Where the request carries none, or
    one not as W3C writes it, the context is empty, and a span made in it is
    the root of a trace of the service's own.
    """
    return _PROPAGATOR.extract(headers, getter=_THE_CALLER)


def trace_parent_of_the_span_open() -> str | None:
    """The ``traceparent`` of the span open where this is asked.

    It is what is kept with an event: the sending of its record is a span
    under the span it names.

    An event is published later, by a thread of the service's own where no
    span is open: what travels with it is what was open when it was recorded.
    None where no span is open.
    """
    span = trace.get_current_span()
    if not span.get_span_context().is_valid:
        return None
    return _context_of(span)


def _context_of(span: trace.Span) -> str | None:
    """The ``traceparent`` of ``span``: the context a call is sent with, and a record."""
    kept: dict[str, str] = {}
    _PROPAGATOR.inject(kept, context=trace.set_span_in_context(span), setter=_THE_CALLEE)
    return kept.get(TRACE_PARENT)


def record_headers(trace_parent: str | None) -> list[tuple[str, bytes]] | None:
    """The headers a record is published with.

    ``traceparent`` where its event kept one, and none where it kept none.
    """
    if trace_parent is None:
        return None
    return [(TRACE_PARENT, trace_parent.encode())]


def trace_parent_in(headers: Iterable[tuple[str, bytes | None]] | None) -> str | None:
    """The ``traceparent`` a record came with, or None where it came with none.

    Not judged here: one not as W3C writes it names no span, and the message
    is processed in a trace of its own. A header the Kafka client gives with
    no value is as none: to fail on one would fail the poll, and again at
    that offset at every reconnect.
    """
    for name, value in headers or ():
        if name == TRACE_PARENT and isinstance(value, bytes):
            return value.decode("latin-1")
    return None


def _safely(hear: Callable[..., None]) -> Callable[..., None]:
    """A listener that lets nothing reach its statement. A failure is logged once, then no more."""

    @functools.wraps(hear)
    def hearing(self: Tracing, *arguments: Any) -> None:
        try:
            hear(self, *arguments)
        except Exception:
            self.failed()

    return hearing


def _span_of(context: Any) -> Any:
    """The span a statement's context holds, if it holds one."""
    return getattr(context, "trace_span", None)


class ACall:
    """A call's span: open from before the call is made until it is answered or fails.

    It is never the current span — a statement made around the call is under
    the span that was open, not under the call. ``headers`` is what the call
    is sent with besides what its maker wrote: the callee's span is this
    one's child.
    """

    def __init__(self, span: trace.Span) -> None:
        self.span = span
        self.headers: dict[str, str] = {}
        _PROPAGATOR.inject(
            self.headers, context=trace.set_span_in_context(span), setter=_THE_CALLEE
        )

    def answered(self, status: int) -> None:
        """The call was answered with ``status``, and the span ends.

        An answer of ``500`` or more is the span in error, as it is on the
        callee's own span; one of ``400`` to ``499`` is not.
        """
        self.span.set_attribute(STATUS_CODE, status)
        if status >= 500:
            self._failed_with(str(status))
        self.span.end()

    def failed(self, error: BaseException) -> None:
        """The call raised, and the span ends in error.

        By the class of what raised and never its message, which holds the
        address that was called.
        """
        self._failed_with(type(error).__name__)
        self.span.end()

    def _failed_with(self, what: str) -> None:
        self.span.set_attribute(ERROR_TYPE, what)
        self.span.set_status(trace.StatusCode.ERROR)


#: A call where no span is made: it has no header, and nothing written on it
#: reaches anywhere. Its span is the API's own invalid one, which keeps nothing.
NO_CALL = ACall(trace.INVALID_SPAN)


def a_call(tracing: Tracing | None, method: str, route: str, *, peer: str) -> ACall:
    """The span of a call about to be made — or no call's, where none is to be made.

    ``route`` is the route as the other service declares it, and never the
    path as it is sent, which may name an account or a customer. ``peer`` is
    that service's name in the platform: the ``service.name`` it gives its
    own spans. A span is made where one is open when the call is made — a
    request's, a message's — and where an endpoint says where spans go.
    """
    if tracing is None or tracing.tracer is None or span_open() is None:
        return NO_CALL
    method = method.upper()
    try:
        return ACall(
            tracing.tracer.start_span(
                f"{method} {route}",
                kind=trace.SpanKind.CLIENT,
                attributes={METHOD: method, ROUTE: route, PEER_SERVICE: peer},
                record_exception=False,
                set_status_on_exception=False,
            )
        )
    except Exception:  # noqa: BLE001 - telemetry must never break a call
        # A span begun and then not made into a call's is dropped, as one never
        # ended is: ended, it would speak of a call that is made without it.
        tracing.failed()
        return NO_CALL


class AMessage:
    """A message's span while the handling of the message runs.

    It is what the delivery says of a failure it deals with itself.
    """

    def __init__(self, span: trace.Span) -> None:
        self.span = span
        self._failed = False

    def failed(self, error: BaseException) -> None:
        """The handling raised, and the delivery deals with it.

        The span is an error by the class of what raised.

        Said once, and by the class alone. The span ends when the handling is
        left.
        """
        if not self._failed:
            self._failed = True
            self.span.set_attribute(ERROR_TYPE, type(error).__name__)
            self.span.set_status(trace.StatusCode.ERROR)


@contextmanager
def handling(
    tracing: Tracing | None, trace_parent: str | None, topic: str
) -> Iterator[AMessage | None]:
    """A message's span, open around the handling of one message and the current span inside it.

    ``trace_parent`` is the context the record came with, or None where it
    came with none: the handling is then the root of a trace of its own.
    Where no endpoint says where spans go, the handling runs as it would with
    nothing open, and None is yielded.

    What is yielded is for a delivery that deals with the handling's
    exception itself: it writes its line and decides inside, where the span is
    the current one and the line carries the trace's id, and says what
    happened by ``failed(error)``. An exception that goes on through is said
    by the span without being told, and the delivery decides outside as it
    did before.
    """
    if tracing is None or tracing.tracer is None:
        yield None
        return
    try:
        span = tracing.tracer.start_span(
            f"{PROCESS} {topic}",
            context=_PROPAGATOR.extract({TRACE_PARENT: trace_parent}) if trace_parent else None,
            kind=trace.SpanKind.CONSUMER,
            attributes={
                MESSAGING_SYSTEM: KAFKA,
                MESSAGING_DESTINATION: topic,
                MESSAGING_OPERATION: PROCESS,
            },
            record_exception=False,
            set_status_on_exception=False,
        )
        token = otel_context.attach(trace.set_span_in_context(span))
    except Exception:  # noqa: BLE001 - telemetry must never break a message's handling
        tracing.failed()
        yield None
        return
    message = AMessage(span)
    try:
        yield message
    except Exception as error:
        message.failed(error)
        raise
    finally:
        otel_context.detach(token)
        span.end()


class APublish:
    """A record's publishing: the span made of sending it, and the headers the record goes with.

    ``headers`` is what the record is sent with: the context the service that
    processes it continues. Where a span is made it is the span's own, as a
    call sends its own; where none is, it is what the event kept. The span is
    never the current one: nothing the publisher does around the sending is
    made under it.
    """

    def __init__(self, span: trace.Span, kept: str | None = None) -> None:
        self.span = span
        self.headers = record_headers(
            _context_of(span) if span.get_span_context().is_valid else kept
        )

    def sent(self) -> None:
        """The broker acknowledged the record, and the span ends."""
        self.span.end()

    def failed(self, error: BaseException) -> None:
        """The sending raised, and the span ends in error.

        By the class of what raised and never its message, which names the
        record's key.
        """
        self.span.set_attribute(ERROR_TYPE, type(error).__name__)
        self.span.set_status(trace.StatusCode.ERROR)
        self.span.end()


@contextmanager
def publishing(tracing: Tracing | None, trace_parent: str | None, topic: str) -> Iterator[APublish]:
    """The publishing of one record: the span made of sending it, and the headers it goes with.

    ``trace_parent`` is what the event kept when it was recorded — what
    ``trace_parent_of_the_span_open`` said then. Where it names a span, the
    sending is a span under it, ``publish`` and the topic, and ``headers`` is
    that span's own context: the message's span of the service that processes
    the record is its child, as the callee's request is under a call. Where
    the event kept none, or one not as W3C writes it, no span is made and
    ``headers`` is what was kept: the message is processed in a trace of its
    own. Where no endpoint says where spans go, none is made either.

    What is yielded is used as a call's is: the record is sent with
    ``headers`` inside this block and nowhere else — the span is open from
    before the record is sent until the broker acknowledged it or the sending
    failed. An exception that goes on through is said by the span without
    being told, and the publisher decides outside as it did before.

    The span is never the current one: a statement or a line of the
    publisher's around the sending is made where it was, under none.
    """
    made: APublish | None = None
    if tracing is not None and tracing.tracer is not None and trace_parent:
        try:
            recorded_in = _PROPAGATOR.extract({TRACE_PARENT: trace_parent})
            if trace.get_current_span(recorded_in).get_span_context().is_valid:
                made = APublish(
                    tracing.tracer.start_span(
                        f"{PUBLISH} {topic}",
                        context=recorded_in,
                        kind=trace.SpanKind.PRODUCER,
                        attributes={
                            MESSAGING_SYSTEM: KAFKA,
                            MESSAGING_DESTINATION: topic,
                            MESSAGING_OPERATION: PUBLISH,
                        },
                        record_exception=False,
                        set_status_on_exception=False,
                    )
                )
        except Exception:  # noqa: BLE001 - telemetry must never break a publishing
            # A span begun and then not made into a publishing's is dropped, as
            # one never ended is.
            tracing.failed()
    if made is None:
        yield APublish(trace.INVALID_SPAN, trace_parent)
        return
    try:
        yield made
    except Exception as error:
        made.failed(error)
        raise
    made.sent()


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
        self.provider = the_provider(service, version=version, environment=environment)
        exporter = OTLPSpanExporter(
            endpoint=f"{endpoint.rstrip('/')}/v1/traces", timeout=EXPORT_SECONDS
        )
        self.provider.add_span_processor(BatchSpanProcessor(exporter))
        self.tracer = self.provider.get_tracer(__name__)

    def failed(self) -> None:
        """The tracing failed. It is written once, in full, and then no more."""
        if self._failure_logged:
            return
        self._failure_logged = True
        logger.exception("the tracing failed; its spans may be incomplete")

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
