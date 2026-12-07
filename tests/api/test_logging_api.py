"""What the real application writes to its log: the standard, on the service itself.

The ledger is where the money is recorded, and its callers are services with
secrets. The application is the service's own — its middleware, its routes,
its handlers — and the handler is the one it writes with in production, here
to a string the test reads.
"""

import io
from collections.abc import Iterator
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.infrastructure.http.correlation import current_request_id
from app.infrastructure.logging import ENVELOPE, REQUEST_ID
from app.main import SERVICE_NAME, create_app
from tests.api.conftest import SUITE_SETTINGS
from tests.support.api import ACCOUNTS, AUTH, METRICS, OPERATIONS, TRANSFER, as_service
from tests.support.ledger import ALICE
from tests.support.logging import assert_all_beside_the_standard, hearing, lines_of
from tests.support.outages import the_database_goes_away
from tests.support.world import open_world

AN_ID = "trace-12345678"
BALANCE = f"{ACCOUNTS}/{{account_reference}}/balance"


@pytest.fixture()
def heard() -> Iterator[io.StringIO]:
    with hearing(SERVICE_NAME, current_request_id) as sink:
        yield sink


def _settings() -> object:
    """The suite's settings with nothing running in the background but the first reconciliation."""
    return SUITE_SETTINGS.model_copy(
        update={
            "reservation_sweep_enabled": False,
            "events_enabled": False,
            "reconciliation_interval_seconds": 3600,
        }
    )


def test_what_the_service_says_of_itself_from_its_start_to_its_end(
    scratch_database, uow_factory, heard
):
    open_world(uow_factory)
    with TestClient(create_app(_settings())):
        pass

    lines = assert_all_beside_the_standard(heard.getvalue(), SERVICE_NAME)
    assert [line["message"] for line in lines] == [
        "database connected",
        "the ledger's own accounts are present",
        "reconciliation stopped",
        "database connections disposed",
    ]
    assert {line["level"] for line in lines} == {"info"}
    assert {line["logger"] for line in lines} == {"app.main"}
    # No request was served, so no line belongs to one.
    assert all(REQUEST_ID not in line for line in lines)

    connected, present, _, _ = lines
    assert connected["database"] == SUITE_SETTINGS.ledger_db_name
    assert connected["server_version"]
    assert isinstance(present["opened"], int)


def test_a_request_is_one_line_naming_its_route_never_its_path(client, heard, uow_factory) -> None:
    open_world(uow_factory)
    refused = client.get(f"{ACCOUNTS}/{uuid4()}", headers={"X-Request-ID": AN_ID})
    lost = client.get("/api/v1/there-is-no-such-route")
    # Asked every few seconds by the platform, at the root and under the API
    # prefix; the metrics are scraped behind their token. A pass says nothing.
    for quiet in (
        "/health/live",
        "/health/ready",
        "/api/v1/health/live",
        "/api/v1/health/ready",
        "/metrics",
    ):
        assert client.get(quiet).status_code == 200
    assert client.get(METRICS, headers=as_service("prometheus")).status_code == 200

    answered = lines_of(
        assert_all_beside_the_standard(heard.getvalue(), SERVICE_NAME), "request answered"
    )
    assert len(answered) == 2
    line, unmatched = answered
    # A refusal is a warning: a caller with no valid credentials says so on
    # every request it makes.
    assert refused.status_code == 401
    assert (line["level"], line["method"], line["route"], line["status"]) == (
        "warning",
        "GET",
        f"{ACCOUNTS}/{{account_reference}}",
        401,
    )
    assert line[REQUEST_ID] == AN_ID == refused.headers["X-Request-ID"]
    assert isinstance(line["duration_ms"], int) and line["duration_ms"] >= 0
    assert list(line) == [*ENVELOPE, REQUEST_ID, "method", "route", "status", "duration_ms"]

    assert (unmatched["level"], unmatched["route"], unmatched["status"]) == (
        "warning",
        "unmatched",
        404,
    )
    assert unmatched[REQUEST_ID] == lost.headers["X-Request-ID"]

    # What the caller sent — an account's number, a path — is nowhere in the log.
    written = heard.getvalue()
    assert refused.request.url.path not in written
    assert "there-is-no-such-route" not in written


def test_a_posting_is_never_written_by_what_it_carries(client, heard, uow_factory) -> None:
    """Which accounts, how much, under which operation id, by whose token:
    none of a posting is in the log."""
    open_world(uow_factory)
    posted = client.post(OPERATIONS, json=TRANSFER, headers={**AUTH, "X-Request-ID": AN_ID})

    assert posted.status_code == 200
    written = heard.getvalue()
    for carried in (
        *AUTH.values(),
        TRANSFER["operation_id"],
        str(ALICE),
        *[value for key, value in TRANSFER.items() if key.endswith("reference")],
    ):
        assert carried not in written
    # A line of a request is made of the standard's fields only.
    (line,) = lines_of(assert_all_beside_the_standard(written, SERVICE_NAME), "request answered")
    assert set(line) == set(ENVELOPE) | {REQUEST_ID, "method", "route", "status", "duration_ms"}
    assert line[REQUEST_ID] == AN_ID


def test_a_request_that_ends_in_an_exception_leaves_one_error_line(
    scratch_database, uow_factory, heard
) -> None:
    open_world(uow_factory)
    application = create_app(_settings())

    @application.get("/api/v1/broken")
    def broken() -> None:
        raise RuntimeError("a bug in the service")

    with TestClient(application, raise_server_exceptions=False) as client:
        response = client.get("/api/v1/broken", headers={"X-Request-ID": AN_ID})

    assert response.status_code == 500
    lines = assert_all_beside_the_standard(heard.getvalue(), SERVICE_NAME)
    assert not lines_of(lines, "request answered")
    (line,) = lines_of(lines, "request failed")
    assert (line["level"], line["route"], line["status"], line[REQUEST_ID]) == (
        "error",
        "/api/v1/broken",
        500,
        AN_ID,
    )
    assert (line["exception_type"], line["exception_message"]) == (
        "RuntimeError",
        "a bug in the service",
    )
    assert "RuntimeError: a bug in the service" in line["exception_stacktrace"]
    assert list(line) == [
        *ENVELOPE,
        REQUEST_ID,
        "method",
        "route",
        "status",
        "duration_ms",
        "exception_type",
        "exception_message",
        "exception_stacktrace",
    ]


def test_a_posting_that_goes_well_leaves_its_one_line_and_nothing_else(
    client, heard, uow_factory
) -> None:
    """The ledger keeps what a posting carried in its books, not in its log: of a
    posting that went well the log holds the request's one line, and nothing else."""
    open_world(uow_factory)
    posted = client.post(OPERATIONS, json=TRANSFER, headers={**AUTH, "X-Request-ID": AN_ID})

    assert posted.status_code == 200
    (line,) = assert_all_beside_the_standard(heard.getvalue(), SERVICE_NAME)
    assert (line["message"], line["route"], line[REQUEST_ID]) == (
        "request answered",
        OPERATIONS,
        AN_ID,
    )


def test_a_failure_a_handler_answers_for_is_in_the_requests_line(scratch_database, heard) -> None:
    """The database is away: the handler answers 503 and leaves the error on the
    request. The caller is told nothing of the database; the request's one line
    says which request it was and what the database said."""
    with TestClient(create_app(_settings())) as client:
        with the_database_goes_away(client):
            refused = client.get(BALANCE.replace("{account_reference}", str(ALICE)), headers=AUTH)

    assert refused.status_code == 503
    lines = assert_all_beside_the_standard(heard.getvalue(), SERVICE_NAME)
    assert not lines_of(lines, "request answered")
    (line,) = lines_of(lines, "request failed")
    assert (line["level"], line["route"], line["status"]) == ("error", BALANCE, 503)
    assert line[REQUEST_ID] == refused.headers["X-Request-ID"]
    assert line["exception_type"] == "OperationalError"
    assert "connection failed" in line["exception_message"]
    # The account asked about is in neither the answer nor the log.
    assert str(ALICE) not in heard.getvalue() + refused.text
