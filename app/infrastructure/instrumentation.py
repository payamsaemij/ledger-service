"""The service's instrumentation: what Prometheus reads of this process.

Four families, kept in a registry that belongs to the application — never the
library's global one, so that two applications in one process, as in the test
suites, do not mix their counts.

- Requests are counted and timed by the middleware in
  ``app.presentation.middleware``, which reads the collectors from here.
- Database statements are timed here, by the engine's own events, so that no
  call site is changed.
- The process and the Python runtime are read by the client library, and the
  event loop by one task started with the application.
- What Kafka answered of the service's sends, and how each delivery of a
  message to its handler ended, is told by the service's Kafka adapters
  through ``producer_answered`` and ``delivery_ended`` — for the topics the
  service told this it has.
- What the service counted of its own work — its operations, by outcome — is
  kept beside these on the same registry, by a module of the service's own,
  and recorded through ``record``.

Nothing is computed for a scrape and nothing queries the database: what a
scrape reads is already in memory. Nothing here may raise into a request:
telemetry must never be able to break a service.

The names, the labels and their allowed values are the platform's metrics
standard (banking-observability, ``docs/standards/metrics.md``).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from typing import Any

from prometheus_client import (
    GC_COLLECTOR,
    PLATFORM_COLLECTOR,
    PROCESS_COLLECTOR,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
)
from sqlalchemy import Engine, event

logger = logging.getLogger(__name__)

#: Where Prometheus reads the service (``app.presentation.api.v1.instrumentation``).
#: A scrape passes through the middleware uncounted.
METRICS_PATH = "/metrics"

#: The buckets of a request's duration, in seconds: from a fast answer to one
#: that waited on every timeout the service has.
REQUEST_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
#: The buckets of a statement's duration, in seconds.
STATEMENT_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0)
#: The buckets of a send to Kafka and of the handling of a delivery, in
#: seconds: from the millisecond a send to a broker on the same host takes,
#: as measured, to the ten seconds a service waits for the broker's answer.
KAFKA_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

#: The topics of the platform: the values the ``topic`` label of the Kafka
#: metrics takes. A topic outside them is ``other`` — a service's settings may
#: name one.
TOPICS = frozenset(
    {"customer.events.v1", "account.events.v1", "transfer.events.v1", "ledger.events.v1"}
)
#: What the broker answered of a send: it took the record, or it did not.
SENT = "sent"
FAILED = "failed"
#: How a delivery of a message to its handler ended.
HANDLED = "handled"
RETRIED = "retried"
DROPPED = "dropped"

#: The methods named in the ``method`` label. Any other is ``OTHER``: a client
#: may send any word it likes as a method, and a label's values must be known
#: in advance.
METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
#: The label of a request that matched no route. Its path is free text.
UNMATCHED = "unmatched"
#: The label of anything outside the known values of its label.
OTHER = "other"

#: The first words of a statement that name its ``kind``.
KINDS = {"SELECT": "select", "INSERT": "insert", "UPDATE": "update", "DELETE": "delete"}

#: How often the event loop is asked whether it ran late, in seconds.
LOOP_SAMPLE_SECONDS = 1.0


def method_of(scope: Mapping[str, Any]) -> str:
    """The label for a request's method: one of the known ones, or ``other``."""
    method = str(scope.get("method", "")).upper()
    return method if method in METHODS else OTHER


def route_of(scope: Mapping[str, Any]) -> str:
    """The label for a request's route: the route as the service declares it.

    ``/api/v1/customers/{customer_id}``, never the path that was sent — that
    names a customer. The framework records the route without the prefix of
    the routers above it, so the prefix is taken from where the route was
    matched on the path. A request that matched no route is ``unmatched``:
    its path is free text, and a label's values must be known in advance.
    """
    declared = getattr(scope.get("route"), "path", None)
    if declared is None:
        return UNMATCHED
    sent = scope["path"].split("/")[1:]  # "/a/b" -> ["a", "b"]
    pattern = declared.split("/")[1:]
    if len(sent) < len(pattern):
        return declared
    # The route matched the end of the path; what lies before it is the prefix.
    tail, prefix = sent[-len(pattern) :], sent[: -len(pattern)]
    if all(
        word.startswith("{") or word == concrete
        for word, concrete in zip(pattern, tail, strict=True)
    ):
        return "/" + "/".join([*prefix, *pattern])
    return declared


def topic_of(topic: object) -> str:
    """The label for a topic of Kafka: one of the platform's, or ``other``."""
    return topic if isinstance(topic, str) and topic in TOPICS else OTHER


def status_class(status: int) -> str:
    """The label for an answer: ``2xx``, ``4xx``, ``5xx`` — a class, never the code."""
    return f"{status // 100}xx" if 100 <= status < 600 else OTHER


def kind_of(statement: object) -> str:
    """The label for a statement: from its first word, never from the statement itself."""
    if not isinstance(statement, str):
        return OTHER
    words = statement.lstrip().split(None, 1)
    return KINDS.get(words[0].upper(), OTHER) if words else OTHER


class Instrumentation:
    """The collectors of one application, and what feeds them.

    ``producing`` and ``consuming`` are the topics of Kafka the service sends
    events to and reads them from: every series of the Kafka metrics is made
    for them at once, so that each is in the first scrape, at zero — a
    failure, which is rare, shows its first rise to ``rate()`` then. A service
    with no such topic has no series of that side.
    """

    def __init__(self, *, producing: Iterable[str] = (), consuming: Iterable[str] = ()) -> None:
        self.registry = CollectorRegistry()
        # What the library knows how to read of the process and of Python.
        self.registry.register(PLATFORM_COLLECTOR)
        self.registry.register(GC_COLLECTOR)
        self.registry.register(PROCESS_COLLECTOR)
        self.requests: Counter = Counter(
            "http_requests",
            "Requests answered, by method, by the route they took and by the class of their"
            " status.",
            ["method", "route", "status"],
            registry=self.registry,
        )
        self.request_seconds: Histogram = Histogram(
            "http_request_duration_seconds",
            "How long a request took, in seconds, from its arrival to its answer.",
            ["method", "route", "status"],
            buckets=REQUEST_BUCKETS,
            registry=self.registry,
        )
        self.requests_in_flight: Gauge = Gauge(
            "http_requests_in_flight",
            "Requests being handled right now.",
            registry=self.registry,
        )
        self.statement_seconds: Histogram = Histogram(
            "db_statement_duration_seconds",
            "How long a database statement took, in seconds, as the service waited for it.",
            ["kind"],
            buckets=STATEMENT_BUCKETS,
            registry=self.registry,
        )
        self.errors: Counter = Counter(
            "db_errors",
            "Database statements that failed.",
            registry=self.registry,
        )
        self.producer_messages: Counter = Counter(
            "kafka_producer_messages",
            "Events sent to Kafka, by topic and by what the broker answered. sent: it acknowledged"
            " the record. failed: it did not, and the event waits in the outbox to be sent again."
            " One count for every send, a retried event among them. Never decreases.",
            ["topic", "outcome"],
            registry=self.registry,
        )
        self.producer_seconds: Histogram = Histogram(
            "kafka_producer_send_duration_seconds",
            "How long one send to Kafka took, in seconds, by topic and by what the broker"
            " answered: from the record being handed to the producer until the broker"
            " acknowledged it, or until the service gave up on it.",
            ["topic", "outcome"],
            buckets=KAFKA_BUCKETS,
            registry=self.registry,
        )
        self.consumer_deliveries: Counter = Counter(
            "kafka_consumer_deliveries",
            "Deliveries of a message of Kafka to its handler, by topic and by how the delivery"
            " ended. handled: the handler returned. retried: it raised, and the message is"
            " delivered again. dropped: it raised on the last delivery the service allows, and"
            " the consumer moves past the message. One count for every delivery. Never"
            " decreases.",
            ["topic", "outcome"],
            registry=self.registry,
        )
        self.consumer_seconds: Histogram = Histogram(
            "kafka_consumer_processing_duration_seconds",
            "How long the handling of one delivery took, in seconds, by topic and by how the"
            " delivery ended: from the record being read until the handler returned or raised.",
            ["topic", "outcome"],
            buckets=KAFKA_BUCKETS,
            registry=self.registry,
        )
        for topic in sorted({topic_of(topic) for topic in producing}):
            for outcome in (SENT, FAILED):
                self.producer_messages.labels(topic, outcome)
                self.producer_seconds.labels(topic, outcome)
        for topic in sorted({topic_of(topic) for topic in consuming}):
            for outcome in (HANDLED, RETRIED, DROPPED):
                self.consumer_deliveries.labels(topic, outcome)
                self.consumer_seconds.labels(topic, outcome)
        self.pool: Gauge = Gauge(
            "db_pool_connections",
            "Connections of the pool, by whether a request holds them.",
            ["state"],
            registry=self.registry,
        )
        self.event_loop_lag: Gauge = Gauge(
            "python_event_loop_lag_seconds",
            "The longest the event loop ran late between two scrapes: what something"
            " blocking took from it.",
            registry=self.registry,
        )
        self._worst_lag = 0.0
        self.event_loop_lag.set_function(self._worst_lag_since_last_read)
        self._loop_watcher: asyncio.Task[None] | None = None
        self._failure_logged = False

    # --- requests ---

    def request_entered(self) -> None:
        """A request has arrived: one more is in flight."""
        self._safely(self.requests_in_flight.inc)

    def request_left(self, scope: Mapping[str, Any], status: int | None, seconds: float) -> None:
        """A request is over: one fewer in flight and, when it was answered, counted and timed.

        ``status`` is ``None`` for a request that ended with neither an answer
        nor a failure — one that was cancelled. It is not counted: it neither
        succeeded nor failed.
        """

        def record() -> None:
            self.requests_in_flight.dec()
            if status is None:
                return
            method, route, klass = method_of(scope), route_of(scope), status_class(status)
            self.requests.labels(method, route, klass).inc()
            self.request_seconds.labels(method, route, klass).observe(seconds)

        self._safely(record)

    # --- the database ---

    def watch_database(self, engine: Engine) -> None:
        """Time what the engine executes, count what fails, and read its pool.

        Called again for the same engine, it adds nothing: the engine's events
        take a listener once.
        """
        event.listen(engine, "before_cursor_execute", self._statement_began)
        event.listen(engine, "after_cursor_execute", self._statement_ended)
        event.listen(engine, "handle_error", self._statement_failed)
        # Read when scraped, from the pool the engine holds then. A pool that
        # keeps no account of its connections — SQLite's in memory — reports none.
        for state, reading in (("idle", "checkedin"), ("in_use", "checkedout")):
            self.pool.labels(state=state).set_function(
                lambda reading=reading: getattr(engine.pool, reading, lambda: 0)()
            )

    def _statement_began(self, conn, cursor, statement, parameters, context, executemany) -> None:
        if context is not None:
            context.metrics_began = time.perf_counter()

    def _statement_ended(self, conn, cursor, statement, parameters, context, executemany) -> None:
        began = getattr(context, "metrics_began", None)
        if began is None:
            return
        kind = kind_of(statement)

        def record() -> None:
            self.statement_seconds.labels(kind).observe(time.perf_counter() - began)

        self._safely(record)

    def _statement_failed(self, context) -> None:
        self._safely(self.errors.inc)

    # --- the event loop ---

    async def start(self) -> None:
        """Begin watching the event loop. ``stop`` ends it."""
        if self._loop_watcher is None:
            self._loop_watcher = asyncio.get_running_loop().create_task(
                self._watch_loop(), name="event-loop-lag"
            )

    async def stop(self) -> None:
        watcher, self._loop_watcher = self._loop_watcher, None
        if watcher is not None:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher

    async def _watch_loop(self) -> None:
        """Sample how late the loop is: a sleep is exact unless something blocked the loop."""
        while True:
            began = time.perf_counter()
            await asyncio.sleep(LOOP_SAMPLE_SECONDS)
            lag = max(0.0, time.perf_counter() - began - LOOP_SAMPLE_SECONDS)
            self._worst_lag = max(self._worst_lag, lag)

    def _worst_lag_since_last_read(self) -> float:
        """What the watcher has seen since the last scrape, which then starts afresh.

        A scrape every fifteen seconds would miss a block of fifty milliseconds
        if it read the last sample alone; so it reads the worst of the interval.
        """
        worst, self._worst_lag = self._worst_lag, 0.0
        return worst

    # --- kafka ---

    def producer_answered(self, topic: str, outcome: str, seconds: float) -> None:
        """One send of an event to Kafka is over: counted and timed by what the broker answered."""

        def record() -> None:
            known = topic_of(topic)
            self.producer_messages.labels(known, outcome).inc()
            self.producer_seconds.labels(known, outcome).observe(seconds)

        self._safely(record)

    def delivery_ended(self, topic: str, outcome: str, seconds: float) -> None:
        """One delivery of a message to its handler is over: counted and timed by how it ended."""

        def record() -> None:
            known = topic_of(topic)
            self.consumer_deliveries.labels(known, outcome).inc()
            self.consumer_seconds.labels(known, outcome).observe(seconds)

        self._safely(record)

    # --- the service's own ---

    def record(self, reading: Callable[..., None], *arguments) -> None:
        """Keep one of the service's own readings — an outcome it counted — under the rule below."""
        self._safely(reading, *arguments)

    # --- the one rule ---

    def _safely(self, record: Callable[..., None], *arguments) -> None:
        """Record without letting anything reach a request. A failure is logged once, then no more."""
        try:
            record(*arguments)
        except Exception:
            if self._failure_logged:
                return
            self._failure_logged = True
            logger.exception("the instrumentation failed; its metrics may be incomplete")
