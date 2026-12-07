"""What a request leaves in the log: one line, with its request id, and nothing of the request.

An operator reads these lines to follow a request a caller complained about.
So a line names the request — its method, its route, its status, how long it
took, and the request id the caller was given — and carries nothing else: no
account, no cursor, no credential. The lines are read as the service writes
them, by its own handler, here to a string instead of the standard output.
"""

import io
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from app.infrastructure.http.correlation import current_request_id
from app.infrastructure.logging import ENVELOPE, REQUEST_ID
from app.main import SERVICE_NAME
from tests.support.api import (
    ACCOUNTS,
    AUTH,
    METRICS,
    OPERATIONS,
    RESERVATIONS,
    TOKENS,
    TRANSFER,
    as_service,
)
from tests.support.ledger import ALICE, BOB
from tests.support.logging import assert_all_beside_the_standard, hearing
from tests.support.world import open_world

AN_ID = "trace-12345678"
BALANCE = f"{ACCOUNTS}/{{account_reference}}/balance"


@pytest.fixture()
def heard() -> Iterator[io.StringIO]:
    with hearing(SERVICE_NAME, current_request_id) as sink:
        yield sink


def _requests(heard: io.StringIO) -> list[dict]:
    """The lines of the requests, every one beside the standard."""
    return [
        line
        for line in assert_all_beside_the_standard(heard.getvalue(), SERVICE_NAME)
        if line["logger"] == "app.presentation.middleware"
    ]


def test_each_request_leaves_one_line_with_the_id_it_was_answered_with(
    client, heard, uow_factory
) -> None:
    open_world(uow_factory)

    echoed = client.get(f"{ACCOUNTS}/{ALICE}/balance", headers={**AUTH, "X-Request-ID": AN_ID})
    minted = client.post(OPERATIONS, json=TRANSFER, headers=AUTH)

    assert echoed.headers["X-Request-ID"] == AN_ID
    assert minted.headers["X-Request-ID"] not in {"", AN_ID}
    assert [
        (line["level"], line["method"], line["route"], line["status"], line[REQUEST_ID])
        for line in _requests(heard)
    ] == [
        ("info", "GET", BALANCE, 200, AN_ID),
        ("info", "POST", OPERATIONS, 200, minted.headers["X-Request-ID"]),
    ]
    # A line of a request is made of the standard's fields, and of nothing else.
    for line in _requests(heard):
        assert list(line) == [*ENVELOPE, REQUEST_ID, "method", "route", "status", "duration_ms"]
        assert isinstance(line["duration_ms"], int) and line["duration_ms"] >= 0


def test_no_line_names_an_account_a_cursor_or_a_credential(client, heard, uow_factory) -> None:
    """A statement's path carries a cursor; an account's paths carry its number;
    every request carries a secret. None of them is written anywhere."""
    open_world(uow_factory)
    in_an_hour = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    hold = {
        "operation_id": "held-1:place",
        "account_reference": str(ALICE),
        "amount": 100,
        "expires_at": in_an_hour,
    }

    client.post(OPERATIONS, json=TRANSFER, headers=AUTH)
    client.get(f"{ACCOUNTS}/{ALICE}", headers=AUTH)
    client.get(f"{ACCOUNTS}/{ALICE}/statement?limit=5", headers=AUTH)
    client.post(RESERVATIONS, json=hold, headers=AUTH)
    client.get(f"{ACCOUNTS}/9099-no-such-account", headers=AUTH)  # unknown: still the same route
    client.get(f"{ACCOUNTS}/{ALICE}", headers=as_service("lending-service"))  # may not: 403

    assert len(_requests(heard)) == 6
    # Everything the service wrote — not only the lines of the requests.
    written = heard.getvalue()
    for secret_of_the_request in (
        str(ALICE),
        str(BOB),
        "9099-no-such-account",
        "held-1",
        "limit=5",
        *TOKENS.values(),
        TRANSFER["operation_id"],
    ):
        assert secret_of_the_request not in written


def test_a_request_that_matched_no_route_is_unmatched_and_its_path_is_not_written(
    client, heard
) -> None:
    """There is no route to name it by — so it is named by none: neither its path
    nor its query string is written, for both are whatever the caller sent."""
    lost = client.get("/api/v1/nothing-here?account_number=901019700101123456", headers=AUTH)

    (line,) = _requests(heard)
    assert (line["level"], line["route"], line["status"]) == ("warning", "unmatched", 404)
    assert line[REQUEST_ID] == lost.headers["X-Request-ID"]
    written = heard.getvalue()
    assert "nothing-here" not in written
    assert "901019700101123456" not in written


def test_a_probe_or_a_scrape_that_passes_says_nothing(client, heard) -> None:
    """Asked every few seconds by the platform, at the root and under the API
    prefix. A pass says nothing; a failure is logged like any other request's."""
    for quiet in (
        "/health/live",
        "/health/ready",
        "/api/v1/health/live",
        "/api/v1/health/ready",
        "/metrics",
    ):
        assert client.get(quiet).status_code == 200
    assert client.get(METRICS, headers=as_service("prometheus")).status_code == 200

    assert _requests(heard) == []


def test_a_refusal_is_a_warning_and_a_success_is_not(client, heard, uow_factory) -> None:
    """A caller whose secret or scope is wrong says so on every request it
    makes: that belongs where a warning is read, not among the success."""
    open_world(uow_factory)

    client.post(OPERATIONS, json=TRANSFER, headers=as_service("lending-service"))  # 403
    client.get(f"{ACCOUNTS}/{ALICE}/balance")  # 401
    client.post(OPERATIONS, json=TRANSFER, headers=AUTH)  # 200

    assert [(line["level"], line["status"]) for line in _requests(heard)] == [
        ("warning", 403),
        ("warning", 401),
        ("info", 200),
    ]
