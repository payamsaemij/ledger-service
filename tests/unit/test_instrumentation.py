"""The instrumentation, held to the metrics standard. The same file is in every service.

Nothing of the platform is needed: the engine here is SQLite in memory, and the
application is a small one with the service's own instrumentation on it.
"""

import asyncio
import time

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, OperationalError

from app.infrastructure import instrumentation as instrumentation_module
from app.infrastructure.instrumentation import (
    DROPPED,
    FAILED,
    HANDLED,
    OTHER,
    RETRIED,
    SENT,
    UNMATCHED,
    Instrumentation,
    kind_of,
    method_of,
    route_of,
    status_class,
    topic_of,
)
from app.presentation.api.v1.instrumentation import router as metrics_router
from app.presentation.middleware import RequestMetricsMiddleware
from tests.support.metrics import (
    CONSUMER_METRICS,
    PRODUCER_METRICS,
    assert_beside_the_standard,
    sample,
    samples,
)

THING = "/api/v1/things/{thing_id}"
#: Two of the platform's topics, for an application that sends to Kafka and reads from it.
PRODUCED = "ledger.events.v1"
CONSUMED = "account.events.v1"


def _of(route: str) -> dict[str, str]:
    return {"method": "GET", "route": route, "status": "2xx"}


def an_application() -> tuple[FastAPI, Instrumentation]:
    """A small application with the service's instrumentation on it, and a database it watches."""
    instrumentation = Instrumentation(producing=(PRODUCED,), consuming=(CONSUMED,))
    application = FastAPI()
    application.state.instrumentation = instrumentation
    application.add_middleware(RequestMetricsMiddleware, instrumentation=instrumentation)
    application.include_router(metrics_router)
    application.state.database = create_engine("sqlite://")
    instrumentation.watch_database(application.state.database)
    inner = APIRouter(prefix="/api/v1")

    @inner.get("/things/{thing_id}")
    def read(thing_id: str) -> dict[str, str]:
        return {"thing_id": thing_id}

    @inner.get("/refused")
    def refused() -> dict[str, str]:
        raise HTTPException(status_code=409, detail="refused")

    @inner.get("/broken")
    def broken() -> dict[str, str]:
        raise RuntimeError("a bug in the service")

    application.include_router(inner)
    return application, instrumentation


@pytest.fixture()
def client() -> TestClient:
    application, _ = an_application()
    return TestClient(application, raise_server_exceptions=False)


# --- requests ---


def test_a_request_is_counted_under_its_declared_route_never_its_path(client):
    client.get("/api/v1/things/cust-4711")
    client.get("/api/v1/things/cust-4711")
    body = client.get("/metrics").text
    counted = sample(body, "http_requests", method="GET", route=THING, status="2xx")
    assert (counted, sample(body, "http_requests_in_flight")) == (2, 0)
    assert "cust-4711" not in body


def test_a_refusal_and_a_failure_are_told_apart(client):
    client.get("/api/v1/refused")
    client.get("/api/v1/broken")
    body = client.get("/metrics").text
    refused = sample(body, "http_requests", method="GET", route="/api/v1/refused", status="4xx")
    failed = sample(body, "http_requests", method="GET", route="/api/v1/broken", status="5xx")
    assert (refused, failed) == (1, 1)


def test_a_request_outside_every_route_is_unmatched_and_a_scrape_is_not_counted(client):
    client.get("/nowhere/customer-42")
    body = client.get("/metrics").text
    assert sample(body, "http_requests", method="GET", route=UNMATCHED, status="4xx") == 1
    assert "customer-42" not in body
    assert not any(labels.get("route") == "/metrics" for _, labels, _ in samples(body))


def test_a_method_from_nowhere_is_other(client):
    client.request("PROPFIND", "/api/v1/things/1")
    body = client.get("/metrics").text
    assert "PROPFIND" not in body
    others = [labels for name, labels, _ in samples(body) if name == "http_requests"]
    assert [label["method"] for label in others] == [OTHER]
    assert others[0]["status"] == "4xx"


def test_the_duration_is_a_histogram(client):
    client.get("/api/v1/things/1")
    body = client.get("/metrics").text
    # The buckets count up to it: the last one holds every request so far.
    every = sample(body, "http_request_duration_seconds", le="+Inf", **_of(THING))
    # And the count: a sample of the histogram with nothing but the request's own labels.
    counted = [
        value
        for name, labels, value in samples(body)
        if name == "http_request_duration_seconds" and labels == _of(THING)
    ]
    assert (every, counted) == (1, [1])


# --- the whole answer ---


def _refused(
    body: str,
    application: dict[str, frozenset[str]] | None = None,
    without: frozenset[str] = frozenset(),
) -> str:
    """What the rule says of an answer it refuses."""
    with pytest.raises(AssertionError) as refused:
        assert_beside_the_standard(body, application, without)
    return str(refused.value)


def test_the_rule_lets_through_what_is_declared_and_refuses_the_rest(client):
    """The rule every service is held by, tried on answers built to break it."""
    client.get("/api/v1/things/1")
    with client.app.state.database.connect() as connection:
        connection.execute(text("SELECT 1"))  # the two histograms have a reading each
    whole = client.get("/metrics").text
    own = {"ledger_posting_operations": frozenset({"outcome"})}
    counted = whole + 'ledger_posting_operations_total{outcome="POSTED"} 1.0\n'

    assert_beside_the_standard(whole)
    assert_beside_the_standard(counted, own)

    # A metric nobody declared, and one declared but not answered.
    assert "is not a metric of the standard" in _refused(counted)
    assert "not exposed: ['ledger_posting_operations']" in _refused(whole, own)
    # A metric of the standard that is missing.
    without = "".join(line for line in whole.splitlines(True) if not line.startswith("db_errors"))
    assert "not exposed: ['db_errors']" in _refused(without)
    # A label beyond the ones declared, on a metric of the service's own and on one of the standard.
    labelled = whole + 'ledger_posting_operations_total{outcome="POSTED",account="42"} 1.0\n'
    stray = whole + 'http_requests_total{method="GET",route="/x",status="2xx",customer="42"} 1.0\n'
    assert "carries ['account']" in _refused(labelled, own)
    assert "carries ['customer']" in _refused(stray)

    # The Kafka metrics of a side the service does not have: left out by name, and by that name alone.
    no_kafka = "".join(
        line
        for line in whole.splitlines(True)
        if not line.startswith(("kafka_producer", "kafka_consumer"))
    )
    assert_beside_the_standard(no_kafka, without=PRODUCER_METRICS | CONSUMER_METRICS)
    assert f"not exposed: {sorted(PRODUCER_METRICS | CONSUMER_METRICS)}" in _refused(no_kafka)
    assert f"not exposed: {sorted(CONSUMER_METRICS)}" in _refused(
        no_kafka, without=PRODUCER_METRICS
    )
    assert "not a Kafka metric to leave out: ['db_errors']" in _refused(
        without, without=frozenset({"db_errors"})
    )


def test_what_the_endpoint_answers(client):
    client.get("/api/v1/things/1")
    engine = client.app.state.database
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    with pytest.raises(OperationalError):
        with engine.connect() as connection:
            connection.execute(text("SELECT * FROM no_such_table"))
    answer = client.get("/metrics")
    assert answer.status_code == 200
    assert answer.headers["content-type"] == CONTENT_TYPE_LATEST
    assert_beside_the_standard(answer.text)
    assert sample(answer.text, "db_errors") == 1
    # Nothing was sent to Kafka nor read from it: every series of its topics is there, at zero.
    assert sample(answer.text, "kafka_producer_messages", topic=PRODUCED, outcome=FAILED) == 0
    assert sample(answer.text, "kafka_consumer_deliveries", topic=CONSUMED, outcome=DROPPED) == 0


def test_a_quiet_database_still_shows_its_zero(client):
    body = client.get("/metrics").text
    assert sample(body, "db_errors") == 0
    assert sample(body, "db_pool_connections", state="idle") == 0
    assert sample(body, "db_pool_connections", state="in_use") == 0


def test_two_applications_never_mix_their_counts():
    first = TestClient(an_application()[0])
    second = TestClient(an_application()[0])
    first.get("/api/v1/things/1")
    asked = dict(method="GET", route=THING, status="2xx")
    assert sample(first.get("/metrics").text, "http_requests", **asked) == 1
    # The second has heard nothing: its HELP lines are there, and not one reading.
    assert sample(second.get("/metrics").text, "http_requests", **asked) is None


def test_the_published_contract_does_not_change():
    application, _ = an_application()
    assert "/metrics" not in application.openapi()["paths"]


class Broken:
    """A collector that cannot take a reading."""

    def labels(self, *values):
        raise ValueError("the instrumentation is broken")


def test_a_broken_instrumentation_never_breaks_a_request(monkeypatch):
    complaints: list[tuple] = []
    # Asked of the logger itself: a suite's logging state, alembic's say, is none
    # of this test's business.
    monkeypatch.setattr(
        instrumentation_module.logger, "exception", lambda *said: complaints.append(said)
    )
    application, instrumentation = an_application()
    instrumentation.requests = Broken()
    with TestClient(application, raise_server_exceptions=False) as client:
        assert client.get("/api/v1/things/1").status_code == 200
        assert client.get("/api/v1/things/1").status_code == 200
    assert len(complaints) == 1


def test_the_services_own_readings_are_kept_under_the_same_rule(monkeypatch):
    complaints: list[tuple] = []
    monkeypatch.setattr(
        instrumentation_module.logger, "exception", lambda *said: complaints.append(said)
    )
    _, instrumentation = an_application()
    kept: list[str] = []

    instrumentation.record(kept.append, "posted")
    instrumentation.record(lambda: 1 / 0)  # a reading of the service's own that is broken
    instrumentation.record(lambda: 1 / 0)

    assert kept == ["posted"]
    assert len(complaints) == 1


# --- the database ---


def test_statements_are_timed_by_their_kind_and_failures_are_counted(tmp_path):
    instrumentation = Instrumentation()
    # In a file, so that its pool keeps an account of its connections, as the
    # service's pool does; SQLite in memory keeps none.
    engine = create_engine(f"sqlite:///{tmp_path / 'statements.db'}")
    instrumentation.watch_database(engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE thing (id INTEGER PRIMARY KEY)"))
        connection.execute(text("INSERT INTO thing (id) VALUES (1)"))
    with engine.connect() as connection:
        connection.execute(text("SELECT id FROM thing"))
        held = generate_latest(instrumentation.registry).decode()
    # While a request holds a connection, the pool says so.
    pool_then = (
        sample(held, "db_pool_connections", state="in_use"),
        sample(held, "db_pool_connections", state="idle"),
    )
    assert pool_then == (1, 0)
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO thing (id) VALUES (1)"))
    with pytest.raises(OperationalError):
        with engine.connect() as connection:
            connection.execute(text("SELECT id FROM no_such_table"))

    body = generate_latest(instrumentation.registry).decode()
    counted = {
        labels["kind"]: value
        for name, labels, value in samples(body)
        if name == "db_statement_duration_seconds" and set(labels) == {"kind"}
    }
    # Only what succeeded is timed: a failed statement is counted, not timed.
    assert counted == {"select": 1, "insert": 1, "other": 1}
    assert sample(body, "db_errors") == 2
    pool = [labels for name, labels, _ in samples(body) if name == "db_pool_connections"]
    assert {state["state"] for state in pool} == {"idle", "in_use"}


# --- the event loop ---


def test_the_event_loop_is_watched_while_the_application_runs(monkeypatch):
    monkeypatch.setattr(instrumentation_module, "LOOP_SAMPLE_SECONDS", 0.01)
    instrumentation = Instrumentation()

    async def scenario() -> None:
        await instrumentation.start()
        await instrumentation.start()  # one watcher, not two
        await asyncio.sleep(0.03)
        time.sleep(0.05)  # something blocks the loop
        await asyncio.sleep(0.03)
        assert len(asyncio.all_tasks()) == 2  # this one and the watcher
        await instrumentation.stop()

    asyncio.run(scenario())
    body = generate_latest(instrumentation.registry).decode()
    lag = sample(body, "python_event_loop_lag_seconds")
    assert lag >= 0.04
    assert instrumentation._loop_watcher is None


# --- kafka ---


def _timed(body: str, histogram: str, topic: str, outcome: str) -> float:
    """How many readings one child of a histogram has: its count, a sample with its own labels alone."""
    counted = [
        value
        for name, labels, value in samples(body)
        if name == histogram and labels == {"topic": topic, "outcome": outcome}
    ]
    assert len(counted) == 1
    return counted[0]


def test_a_send_is_counted_and_timed_by_what_the_broker_answered():
    _, instrumentation = an_application()
    instrumentation.producer_answered(PRODUCED, SENT, 0.02)
    instrumentation.producer_answered(PRODUCED, SENT, 0.03)
    instrumentation.producer_answered(PRODUCED, FAILED, 10.0)

    body = generate_latest(instrumentation.registry).decode()
    sent, failed = dict(topic=PRODUCED, outcome=SENT), dict(topic=PRODUCED, outcome=FAILED)
    assert (
        sample(body, "kafka_producer_messages", **sent),
        sample(body, "kafka_producer_messages", **failed),
    ) == (2, 1)
    assert (
        _timed(body, "kafka_producer_send_duration_seconds", PRODUCED, SENT),
        _timed(body, "kafka_producer_send_duration_seconds", PRODUCED, FAILED),
    ) == (2, 1)
    # Where the time was put: the failed send, of ten seconds, in the last bucket alone.
    assert sample(body, "kafka_producer_send_duration_seconds", le="10.0", **failed) == 1
    assert sample(body, "kafka_producer_send_duration_seconds", le="5.0", **failed) == 0


def test_a_delivery_is_counted_and_timed_by_how_it_ended():
    _, instrumentation = an_application()
    for outcome in (HANDLED, RETRIED, DROPPED):
        instrumentation.delivery_ended(CONSUMED, outcome, 0.01)

    body = generate_latest(instrumentation.registry).decode()
    assert [
        sample(body, "kafka_consumer_deliveries", topic=CONSUMED, outcome=outcome)
        for outcome in (HANDLED, RETRIED, DROPPED)
    ] == [1, 1, 1]
    assert [
        _timed(body, "kafka_consumer_processing_duration_seconds", CONSUMED, outcome)
        for outcome in (HANDLED, RETRIED, DROPPED)
    ] == [1, 1, 1]


def test_every_series_of_the_topics_a_service_has_is_in_the_first_scrape_at_zero():
    """A failure is rare: its series must be there before the first one, or its first rise is seen by no rate."""
    instrumentation = Instrumentation(producing=(PRODUCED,), consuming=(CONSUMED,))
    body = generate_latest(instrumentation.registry).decode()

    assert [
        sample(body, "kafka_producer_messages", topic=PRODUCED, outcome=outcome)
        for outcome in (SENT, FAILED)
    ] == [0, 0]
    assert [
        sample(body, "kafka_consumer_deliveries", topic=CONSUMED, outcome=outcome)
        for outcome in (HANDLED, RETRIED, DROPPED)
    ] == [0, 0, 0]
    assert _timed(body, "kafka_producer_send_duration_seconds", PRODUCED, FAILED) == 0
    assert _timed(body, "kafka_consumer_processing_duration_seconds", CONSUMED, DROPPED) == 0


def test_a_service_has_series_of_its_topics_and_of_the_sides_it_has():
    body = generate_latest(Instrumentation(producing=(PRODUCED,)).registry).decode()
    assert sample(body, "kafka_producer_messages", topic=PRODUCED, outcome=SENT) == 0
    # It reads nothing from Kafka: not one reading of the consumer's, and nothing of another topic.
    names = {name for name, _, _ in samples(body) if name.startswith("kafka_")}
    assert names == {"kafka_producer_messages", "kafka_producer_send_duration_seconds"}
    assert sample(body, "kafka_producer_messages", topic=CONSUMED, outcome=SENT) is None


def test_a_topic_outside_the_platform_is_other():
    instrumentation = Instrumentation(producing=("a.topic.of.another.kind",))
    instrumentation.producer_answered("a.topic.of.another.kind", SENT, 0.01)

    body = generate_latest(instrumentation.registry).decode()
    assert sample(body, "kafka_producer_messages", topic=OTHER, outcome=SENT) == 1
    assert (
        sample(body, "kafka_producer_messages", topic=OTHER, outcome=FAILED) == 0
    )  # made with the topic
    assert "another.kind" not in body
    assert (topic_of(PRODUCED), topic_of(None), topic_of("kafka")) == (PRODUCED, OTHER, OTHER)


def test_a_broken_kafka_counter_never_reaches_a_send_nor_a_delivery(monkeypatch):
    complaints: list[tuple] = []
    monkeypatch.setattr(
        instrumentation_module.logger, "exception", lambda *said: complaints.append(said)
    )
    _, instrumentation = an_application()
    instrumentation.producer_messages = Broken()
    instrumentation.consumer_seconds = Broken()

    instrumentation.producer_answered(PRODUCED, SENT, 0.01)  # raises nothing
    instrumentation.producer_answered(PRODUCED, SENT, 0.01)
    instrumentation.delivery_ended(CONSUMED, HANDLED, 0.01)

    # One line for all of it, and the deliveries are still counted: another collector took them.
    assert len(complaints) == 1
    body = generate_latest(instrumentation.registry).decode()
    assert sample(body, "kafka_consumer_deliveries", topic=CONSUMED, outcome=HANDLED) == 1


# --- the names of things ---


def test_kinds_methods_and_classes():
    assert kind_of("SELECT 1") == "select"
    assert kind_of("  insert INTO t (a) VALUES (1)") == "insert"
    assert kind_of("WITH x AS (SELECT 1) SELECT * FROM x") == OTHER
    assert kind_of(None) == OTHER
    assert kind_of("") == OTHER
    assert [status_class(code) for code in (201, 307, 404, 503, 600)] == [
        "2xx",
        "3xx",
        "4xx",
        "5xx",
        OTHER,
    ]
    assert method_of({"method": "get"}) == "GET"
    assert method_of({"method": "PROPFIND"}) == OTHER
    assert method_of({}) == OTHER


def test_a_route_is_named_with_the_prefix_of_its_routers():
    class Declared:
        path = "/things/{thing_id}"

    named = route_of({"route": Declared(), "path": "/api/v1/things/42"})
    assert named == "/api/v1/things/{thing_id}"
    assert route_of({"route": Declared(), "path": "/things/42"}) == "/things/{thing_id}"
    assert route_of({"route": Declared(), "path": "/api/v1/things"}) == "/things/{thing_id}"
    assert route_of({"path": "/anywhere/42"}) == UNMATCHED
    assert route_of({}) == UNMATCHED
