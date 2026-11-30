"""What a request leaves in the log: one line, with its request id, and nothing of the request.

An operator reads these lines to follow a request a caller complained about.
So a line names the request — its route, its status, how long it took, and
the request id the caller was given — and carries nothing else: no account,
no cursor, no credential.
"""

import logging
import re
from datetime import UTC, datetime, timedelta

import pytest

from tests.support.api import ACCOUNTS, AUTH, OPERATIONS, RESERVATIONS, TOKENS, TRANSFER, as_service
from tests.support.ledger import ALICE, BOB
from tests.support.world import open_world

LOGGER = "app.presentation.middleware"
AN_ID = r"[0-9a-f]{32}"


@pytest.fixture(autouse=True)
def hear_information(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


def _records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == LOGGER]


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in _records(caplog)]


def test_each_request_leaves_one_line_with_the_id_it_was_answered_with(
    client, caplog, uow_factory
) -> None:
    open_world(uow_factory)

    echoed = client.get(
        f"{ACCOUNTS}/{ALICE}/balance", headers={**AUTH, "X-Request-ID": "trace-12345678"}
    )
    minted = client.post(OPERATIONS, json=TRANSFER, headers=AUTH)

    assert echoed.headers["X-Request-ID"] == "trace-12345678"
    assert re.fullmatch(
        r"GET /api/v1/accounts/\{account_reference\}/balance -> 200 in \d+ms \(request-id=trace-12345678\)",
        _lines(caplog)[0],
    )
    assert minted.headers["X-Request-ID"] not in {"", "trace-12345678"}
    assert re.fullmatch(
        rf"POST /api/v1/operations -> 200 in \d+ms \(request-id={minted.headers['X-Request-ID']}\)",
        _lines(caplog)[1],
    )


def test_no_line_names_an_account_a_cursor_or_a_credential(client, caplog, uow_factory) -> None:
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

    assert len(_lines(caplog)) == 6
    # The service's own loggers: the test client's logs its own requests.
    logged = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith("app.")
    )
    for secret_of_the_request in (
        str(ALICE),
        str(BOB),
        "9099-no-such-account",
        "held-1",
        *TOKENS.values(),
    ):
        assert secret_of_the_request not in logged


def test_a_request_that_matched_no_route_is_named_by_its_path(client, caplog) -> None:
    """There is no route to name it by — and the query string is still not written."""
    client.get("/api/v1/nothing-here?account_number=901019700101123456", headers=AUTH)

    assert re.fullmatch(
        rf"GET /api/v1/nothing-here -> 404 in \d+ms \(request-id={AN_ID}\)", _lines(caplog)[0]
    )


def test_a_probe_that_passes_says_nothing(client, caplog) -> None:
    assert client.get("/health/live").status_code == 200
    assert client.get("/api/v1/health/ready").status_code == 200

    assert _lines(caplog) == []


def test_a_refusal_is_a_warning_and_a_success_is_not(client, caplog, uow_factory) -> None:
    """A caller whose secret or scope is wrong says so on every request it
    makes: that belongs where a warning is read, not among the success."""
    open_world(uow_factory)

    client.post(OPERATIONS, json=TRANSFER, headers=as_service("lending-service"))  # 403
    client.get(f"{ACCOUNTS}/{ALICE}/balance")  # 401
    client.post(OPERATIONS, json=TRANSFER, headers=AUTH)  # 200

    heard = [
        (record.levelno, record.getMessage().split(" -> ")[1][:3])
        for record in caplog.records
        if record.name == LOGGER
    ]
    assert heard == [(logging.WARNING, "403"), (logging.WARNING, "401"), (logging.INFO, "200")]
