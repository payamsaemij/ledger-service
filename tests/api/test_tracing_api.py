"""What the real service sends to the Collector: the traces standard, on the service itself.

The application is the service's own — its middleware, its routes, its engine
— with the address of a Collector of the test's own for where its spans go.
What that Collector was sent is read as it came, on the wire.
"""

import io
import socket
import time
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.infrastructure.http.correlation import current_request_id
from app.infrastructure.instrumentation import UNMATCHED
from app.infrastructure.logging import SPAN_ID, TRACE_ID
from app.infrastructure.tracing import (
    ENVIRONMENT,
    METHOD,
    NAMESPACE,
    OPERATION,
    ROUTE,
    SCHEME,
    STATUS_CODE,
    SYSTEM,
    VERSION,
)
from app.main import SERVICE_NAME, create_app
from tests.api.conftest import SUITE_SETTINGS
from tests.support.api import ACCOUNTS, AUTH
from tests.support.events import A_CALLERS_SPAN, A_TRACE, A_TRACE_PARENT
from tests.support.ledger import ALICE
from tests.support.logging import assert_all_beside_the_standard, hearing, lines_of
from tests.support.tracing import (
    CLIENT,
    ON_THE_RESOURCE,
    SERVER,
    UNSET,
    a_collector,
    as_sent,
    assert_beside_the_standard,
    the_span,
)
from tests.support.world import open_world

BALANCE = f"{ACCOUNTS}/{{account_reference}}/balance"

#: What a request carries that no span may: an account's number in its path,
#: and a phone number in its query.
NOT_THERE = "9876500001234"
A_PHONE = "09120000000"


def _settings(endpoint: str | None) -> object:
    """The suite's settings with nothing running in the background but the first reconciliation, and its spans sent to ``endpoint``."""
    return SUITE_SETTINGS.model_copy(
        update={
            "reservation_sweep_enabled": False,
            "events_enabled": False,
            "reconciliation_interval_seconds": 3600,
            "otel_exporter_otlp_endpoint": endpoint,
        }
    )


@pytest.fixture()
def heard() -> Iterator[io.StringIO]:
    with hearing(SERVICE_NAME, current_request_id) as sink:
        yield sink


def test_a_request_is_sent_as_one_span_with_its_statements_under_it_and_nothing_of_the_request(
    scratch_database, uow_factory, heard
) -> None:
    open_world(uow_factory)
    with (
        a_collector() as collector,
        TestClient(create_app(_settings(collector.url))) as client,
    ):
        balance = client.get(f"{ACCOUNTS}/{ALICE}/balance?phone={A_PHONE}", headers=AUTH)
        nothing = client.get(f"/api/v1/nothing-{NOT_THERE}?phone={A_PHONE}", headers=AUTH)
        probe = client.get("/health/live")

    assert (balance.status_code, nothing.status_code, probe.status_code) == (200, 404, 200)
    sent = as_sent(collector)
    assert {span["service"] for span in sent} == {SERVICE_NAME}
    for span in sent:
        assert set(span["resource"]) == ON_THE_RESOURCE
        assert (span["resource"][VERSION], span["resource"][ENVIRONMENT]) == (
            SUITE_SETTINGS.app_version,
            SUITE_SETTINGS.environment,
        )

    request = the_span(sent, f"GET {BALANCE}")
    assert (request["kind"], request["parent_span_id"], request["status"]) == (SERVER, "", UNSET)
    assert request["attributes"] == {
        METHOD: "GET",
        SCHEME: "http",
        ROUTE: BALANCE,
        STATUS_CODE: 200,
    }
    statements = [span for span in sent if span["kind"] == CLIENT]
    assert statements, "a request that reads the ledger left no statement's span"
    assert {span["name"] for span in statements} == {"SELECT"}
    for statement in statements:
        assert (statement["trace_id"], statement["parent_span_id"]) == (
            request["trace_id"],
            request["span_id"],
        )
        assert statement["attributes"] == {
            SYSTEM: "postgresql",
            OPERATION: "SELECT",
            NAMESPACE: SUITE_SETTINGS.ledger_db_name,
        }

    # A request that matched no route is named so, a probe is not traced at all,
    # and what the requests carried is nowhere in what was sent.
    unmatched = the_span(sent, "GET unmatched")
    assert unmatched["attributes"] == {
        METHOD: "GET",
        SCHEME: "http",
        STATUS_CODE: 404,
    }
    assert not [span for span in sent if "health" in span["name"]]
    assert_beside_the_standard(sent)
    for _path, _content_type, body in collector.requests:
        assert NOT_THERE.encode() not in body
        assert A_PHONE.encode() not in body

    # Each request's line and its span are found together, by the trace's id and by the span's.
    lines = assert_all_beside_the_standard(heard.getvalue(), SERVICE_NAME)
    answered = {line["route"]: line for line in lines_of(lines, "request answered")}
    assert set(answered) == {BALANCE, UNMATCHED}
    assert (answered[BALANCE][TRACE_ID], answered[BALANCE][SPAN_ID]) == (
        request["trace_id"],
        request["span_id"],
    )
    assert (answered[UNMATCHED][TRACE_ID], answered[UNMATCHED][SPAN_ID]) == (
        unmatched["trace_id"],
        unmatched["span_id"],
    )


def test_a_request_that_comes_in_a_caller_s_trace_is_answered_in_it(
    scratch_database, uow_factory, heard
) -> None:
    """The one header of a request that is read: the request's span is the caller's call's child,
    its statements are under it in the same trace, and its line names that trace."""
    open_world(uow_factory)
    with (
        a_collector() as collector,
        TestClient(create_app(_settings(collector.url))) as client,
    ):
        balance = client.get(
            f"{ACCOUNTS}/{ALICE}/balance", headers={**AUTH, "traceparent": A_TRACE_PARENT}
        )

    assert balance.status_code == 200
    sent = as_sent(collector)
    request = the_span(sent, f"GET {BALANCE}")
    assert (request["kind"], request["trace_id"], request["parent_span_id"]) == (
        SERVER,
        A_TRACE,
        A_CALLERS_SPAN,
    )
    assert request["attributes"] == {
        METHOD: "GET",
        SCHEME: "http",
        ROUTE: BALANCE,
        STATUS_CODE: 200,
    }
    statements = [span for span in sent if span["kind"] == CLIENT]
    assert statements
    for statement in statements:
        assert (statement["trace_id"], statement["parent_span_id"]) == (
            A_TRACE,
            request["span_id"],
        )
    assert {span["trace_id"] for span in sent} == {A_TRACE}
    assert_beside_the_standard(sent)
    lines = assert_all_beside_the_standard(heard.getvalue(), SERVICE_NAME)
    (line,) = [line for line in lines_of(lines, "request answered") if line["route"] == BALANCE]
    assert (line[TRACE_ID], line[SPAN_ID]) == (A_TRACE, request["span_id"])


def test_where_no_endpoint_is_configured_nothing_is_sent_and_no_line_carries_the_ids(
    scratch_database, uow_factory, heard
) -> None:
    open_world(uow_factory)
    with a_collector() as collector, TestClient(create_app(_settings(None))) as client:
        balance = client.get(f"{ACCOUNTS}/{ALICE}/balance", headers=AUTH)

    assert balance.status_code == 200
    assert collector.requests == []
    lines = assert_all_beside_the_standard(heard.getvalue(), SERVICE_NAME)
    (line,) = [line for line in lines if line["message"] == "request answered"]
    assert line["route"] == BALANCE
    assert TRACE_ID not in line and SPAN_ID not in line


def test_a_collector_that_is_away_costs_the_service_one_line_and_no_long_shutdown(
    scratch_database, uow_factory, heard
) -> None:
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        # Nothing listens there: the socket that held the port is closed with the block.
        nowhere = f"http://127.0.0.1:{reserved.getsockname()[1]}"
    open_world(uow_factory)
    began = time.monotonic()
    with TestClient(create_app(_settings(nowhere))) as client:
        balance = client.get(f"{ACCOUNTS}/{ALICE}/balance", headers=AUTH)
    stopped_in = time.monotonic() - began

    assert balance.status_code == 200
    assert stopped_in < 8, stopped_in
    lines = assert_all_beside_the_standard(heard.getvalue(), SERVICE_NAME)
    # The try to send at shutdown is a warning and an error: the first line goes through, the rest is held back.
    assert [(line["level"], line["logger"]) for line in lines if line["logger"].startswith("opentelemetry")] == [
        ("warning", "opentelemetry.exporter.otlp.proto.http.trace_exporter")
    ]
