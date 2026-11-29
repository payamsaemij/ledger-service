"""Who may call what: service-to-service authorization through the real application.

A service proves what it is with a secret of its own, and may do only what
its scopes say. Every endpoint is called by a service that holds the scope it
takes and by one that does not. The second is always refused with ``403``; the
refusal names the service and the scope it lacks, nothing changes, and no
secret is ever echoed back.

The financial rules get tests of their own: each kind of operation is its
own scope, and an operation is corrected only by a service allowed to post
that kind. Who asked for a correction is the service that asked: the ledger
takes it from the authentication, never from the request.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from app.application.ledger.authorization import Scope
from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.domain.ledger import Direction, OperationId
from tests.support.api import (
    ACCOUNTS,
    AUTH,
    EVENTS,
    METRICS,
    OPERATIONS,
    RECONCILIATION,
    RESERVATIONS,
    TOKENS,
    TRANSFER,
    as_service,
)
from tests.support.ledger import ALICE, BOB, CASH, line
from tests.support.world import open_world

#: Two services at the ends of the model: one that may read accounts and
#: nothing more, and a scraper that may read the metrics and nothing else.
READER, SCRAPER = "statement-reader", "prometheus"
REFUSED = {"detail": "invalid or missing service token"}
IN_AN_HOUR = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
POSTED = "posted-1:execute"
CAPTURE_LINES = [
    {"account_reference": str(ALICE), "direction": "DEBIT", "amount": 10},
    {"account_reference": str(BOB), "direction": "CREDIT", "amount": 10},
]
LOAN = {
    "operation_id": "loan-1:disburse",
    "type": "LOAN_DISBURSEMENT",
    "account_reference": str(BOB),
    "amount": 500,
}
HOLD = {
    "operation_id": "held-1:place",
    "account_reference": str(ALICE),
    "amount": 100,
    "expires_at": IN_AN_HOUR,
}


@dataclass(frozen=True)
class Endpoint:
    """One endpoint: the scope it takes, a service that holds it, how to call it, what that service gets."""

    scope: Scope
    holder: str
    call: object
    allowed: int


def _get(path: str):
    return lambda client, headers, ready: client.get(path, headers=headers)


def _post(path: str, body):
    return lambda client, headers, ready: client.post(path, json=body, headers=headers)


def _posting(**changes):
    """The standard transfer request, under a fresh operation id, with ``changes`` over it."""

    def call(client, headers, ready):
        return client.post(
            OPERATIONS,
            json={**TRANSFER, "operation_id": f"{ready['fresh']}:execute", **changes},
            headers=headers,
        )

    return call


def _of_held(suffix: str, body=None):
    def call(client, headers, ready):
        path = f"{RESERVATIONS}/{ready['held']}{suffix}"
        return (
            client.post(path, json=body, headers=headers)
            if body
            else client.get(path, headers=headers)
        )

    return call


ENDPOINTS = [
    Endpoint(Scope.ACCOUNTS_READ, READER, _get(f"{ACCOUNTS}/{ALICE}"), 200),
    Endpoint(Scope.ACCOUNTS_READ, READER, _get(f"{ACCOUNTS}/{ALICE}/balance"), 200),
    Endpoint(Scope.ACCOUNTS_READ, READER, _get(f"{ACCOUNTS}/{ALICE}/statement"), 200),
    Endpoint(Scope.TRANSFERS_WRITE, "transfer-service", _posting(), 200),
    Endpoint(Scope.TRANSFERS_WRITE, "transfer-service", _posting(type="EXTERNAL_TRANSFER"), 200),
    Endpoint(
        Scope.LOANS_WRITE,
        "lending-service",
        _posting(type="LOAN_DISBURSEMENT", account_reference=str(BOB), amount=500),
        200,
    ),
    Endpoint(
        Scope.LOANS_WRITE,
        "lending-service",
        _post(
            OPERATIONS,
            {**LOAN, "type": "LOAN_REPAYMENT", "account_reference": str(ALICE), "interest": 0},
        ),
        200,
    ),
    Endpoint(Scope.OPERATIONS_READ, "auditor", _get(f"{OPERATIONS}/{POSTED}"), 200),
    Endpoint(
        Scope.CORRECTIONS_WRITE,
        "transfer-service",
        _post(f"{OPERATIONS}/{POSTED}/reverse", {"operation_id": "r1", "reason": "why"}),
        200,
    ),
    Endpoint(
        Scope.CORRECTIONS_WRITE,
        "transfer-service",
        _post(
            f"{OPERATIONS}/{POSTED}/adjust",
            {"operation_id": "a1", "reason": "why", "lines": CAPTURE_LINES},
        ),
        200,
    ),
    Endpoint(
        Scope.RESERVATIONS_WRITE,
        "transfer-service",
        _post(RESERVATIONS, {**HOLD, "operation_id": "another"}),
        201,
    ),
    Endpoint(Scope.RESERVATIONS_READ, "transfer-service", _of_held(""), 200),
    Endpoint(
        Scope.RESERVATIONS_WRITE,
        "transfer-service",
        _of_held("/capture", {"lines": CAPTURE_LINES}),
        201,
    ),
    Endpoint(
        Scope.RESERVATIONS_WRITE, "transfer-service", _of_held("/release", {"reason": "done"}), 200
    ),
    Endpoint(Scope.RECONCILIATION_READ, "back-office", _get(RECONCILIATION), 200),
    Endpoint(
        Scope.RECONCILIATION_REBUILD, "back-office", _post(f"{RECONCILIATION}/rebuild", None), 200
    ),
    Endpoint(Scope.EVENTS_MANAGE, "back-office", _get(f"{EVENTS}/dead-letters"), 200),
    Endpoint(Scope.EVENTS_MANAGE, "back-office", _post(f"{EVENTS}/dead-letters/replay", None), 200),
    Endpoint(Scope.EVENTS_MANAGE, "back-office", _get(f"{EVENTS}/abandoned"), 200),
    Endpoint(Scope.EVENTS_MANAGE, "back-office", _post(f"{EVENTS}/abandoned/requeue", None), 200),
    Endpoint(Scope.METRICS_READ, SCRAPER, _get(METRICS), 200),
]
IDS = [endpoint.scope.value for endpoint in ENDPOINTS]


def _without_the_scope(endpoint: Endpoint) -> str:
    """A known service that holds every scope but the one the endpoint takes."""
    return SCRAPER if endpoint.scope is not Scope.METRICS_READ else READER


def _a_world_with(client, uow_factory) -> dict:
    """A posted transfer and an active hold: something for every endpoint to act on."""
    open_world(uow_factory)
    client.post(OPERATIONS, json={**TRANSFER, "operation_id": POSTED}, headers=AUTH)
    held = client.post(RESERVATIONS, json=HOLD, headers=AUTH).json()["reservation_id"]
    return {"fresh": "probe", "held": held}


def _balance(client, account=ALICE) -> int:
    return client.get(f"{ACCOUNTS}/{account}/balance", headers=AUTH).json()["balance"]


def _hold_status(client, held: str) -> str:
    return client.get(f"{RESERVATIONS}/{held}", headers=AUTH).json()["status"]


def _reverse(client, service: str, target: str, reversal_id: str, **extra):
    return client.post(
        f"{OPERATIONS}/{target}/reverse",
        json={"operation_id": reversal_id, "reason": "sent twice", **extra},
        headers=as_service(service),
    )


def _requester_of_reversal(uow_factory, target: str) -> str:
    with uow_factory() as uow:
        entry = uow.journal.find_by_operation(OperationId(target))
        reversal = uow.journal.reversal_of(entry.entry_id)
        uow.rollback()
    return reversal.requested_by


class TestEveryEndpointTakesItsScope:
    @pytest.mark.parametrize("endpoint", ENDPOINTS, ids=IDS)
    def test_a_service_without_the_scope_is_refused_and_nothing_happens(
        self, client, uow_factory, endpoint
    ) -> None:
        service = _without_the_scope(endpoint)
        ready = _a_world_with(client, uow_factory)

        response = endpoint.call(client, as_service(service), ready)

        assert response.status_code == 403, response.text
        assert response.json() == {
            "detail": f"{service} may not do this: it lacks {endpoint.scope.value}"
        }
        assert TOKENS[service] not in response.text
        assert (_balance(client, ALICE), _balance(client, BOB)) == (
            875,
            100,
        )  # the world as it was built
        assert _hold_status(client, ready["held"]) == "ACTIVE"

    @pytest.mark.parametrize("endpoint", ENDPOINTS, ids=IDS)
    def test_a_service_with_the_scope_gets_through(self, client, uow_factory, endpoint) -> None:
        """Whatever the endpoint then says about the request, it is not a refusal of the caller."""
        ready = _a_world_with(client, uow_factory)

        response = endpoint.call(client, as_service(endpoint.holder), ready)

        assert response.status_code == endpoint.allowed, response.text


class TestAuthentication:
    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"X-Service-Token": ""},
            {"X-Service-Token": "wrong" * 8},
            {"X-Service-Token": "a" * 300},
        ],
        ids=["no token", "an empty token", "a wrong token", "a very long token"],
    )
    def test_no_service_is_refused_with_the_same_answer_whatever_it_sends(
        self, client, headers
    ) -> None:
        response = client.get(f"{ACCOUNTS}/{ALICE}/balance", headers=headers)

        assert response.status_code == 401
        assert response.json() == REFUSED

    def test_the_health_probes_stay_open(self, client) -> None:
        assert client.get("/health/live").status_code == 200
        assert client.get("/api/v1/health/ready").status_code == 200


class TestEachKindOfOperationIsItsOwnScope:
    def test_the_transfer_service_does_not_disburse_loans(self, client, uow_factory) -> None:
        open_world(uow_factory)

        response = client.post(OPERATIONS, json=LOAN, headers=as_service("transfer-service"))

        assert response.status_code == 403
        assert response.json() == {
            "detail": "transfer-service may not do this: it lacks loans:write"
        }
        assert _balance(client, BOB) == 0
        # Nothing was recorded: the id is still the lending service's to use.
        posted = client.post(OPERATIONS, json=LOAN, headers=as_service("lending-service"))
        assert (posted.status_code, posted.json()["result"]) == (200, "POSTED")

    def test_the_lending_service_does_not_post_transfers(self, client, uow_factory) -> None:
        open_world(uow_factory)

        response = client.post(OPERATIONS, json=TRANSFER, headers=as_service("lending-service"))

        assert response.status_code == 403
        assert response.json() == {
            "detail": "lending-service may not do this: it lacks transfers:write"
        }
        assert _balance(client, BOB) == 0

    def test_a_service_that_may_read_may_not_post(self, client, uow_factory) -> None:
        open_world(uow_factory)

        read = client.get(f"{ACCOUNTS}/{ALICE}/balance", headers=as_service(READER))
        written = client.post(OPERATIONS, json=TRANSFER, headers=as_service(READER))

        assert read.status_code == 200
        assert written.status_code == 403


class TestCorrectingAnOperation:
    def test_an_operation_is_corrected_only_by_a_service_allowed_to_post_its_kind(
        self, client, uow_factory
    ) -> None:
        """The transfer service may undo a transfer and may not touch a loan: whoever may undo an
        operation could have posted it."""
        _a_world_with(client, uow_factory)
        client.post(OPERATIONS, json=LOAN, headers=AUTH)

        own = _reverse(client, "transfer-service", POSTED, "r1")
        foreign = _reverse(client, "transfer-service", "loan-1:disburse", "r2")

        assert (own.status_code, foreign.status_code) == (200, 403)
        assert foreign.json() == {
            "detail": "transfer-service may not do this: it lacks loans:write"
        }
        assert _balance(client, BOB) == 500  # the loan stands

    def test_correcting_alone_does_not_reach_an_operation_of_a_kind(
        self, client, uow_factory
    ) -> None:
        """The auditor may correct, and may post nothing: so it may not undo a transfer."""
        _a_world_with(client, uow_factory)

        response = _reverse(client, "auditor", POSTED, "r1")

        assert response.status_code == 403
        assert response.json() == {"detail": "auditor may not do this: it lacks transfers:write"}

    def test_an_operation_of_no_kind_in_particular_takes_only_correcting(
        self, client, uow_factory
    ) -> None:
        """A posting of nobody's kind — a funding entry, say — has no kind rule."""
        open_world(uow_factory)
        PostJournalHandler(uow_factory()).handle(
            PostJournalCommand(
                OperationId("plain-1"),
                (line(CASH, Direction.DEBIT, 10), line(ALICE, Direction.CREDIT, 10)),
            )
        )

        response = _reverse(client, "auditor", "plain-1", "r1")

        assert (response.status_code, response.json()["result"]) == (200, "POSTED")

    def test_who_asked_is_the_service_that_asked_however_the_request_names_it(
        self, client, uow_factory
    ) -> None:
        open_world(uow_factory)
        for number in (1, 2):
            client.post(
                OPERATIONS,
                json={**TRANSFER, "operation_id": f"transfer-{number}:execute"},
                headers=AUTH,
            )

        claimed = _reverse(
            client, "transfer-service", "transfer-1:execute", "r1", requested_by="someone else"
        )
        unnamed = _reverse(client, "back-office", "transfer-2:execute", "r2")

        assert (claimed.status_code, unnamed.status_code) == (200, 200)
        assert _requester_of_reversal(uow_factory, "transfer-1:execute") == "transfer-service"
        assert _requester_of_reversal(uow_factory, "transfer-2:execute") == "back-office"


class TestTheDocumentedContract:
    def test_the_api_document_says_how_to_authenticate_and_what_a_call_may_cost(
        self, client
    ) -> None:
        openapi = client.get("/openapi.json")
        document = openapi.json()

        assert document["components"]["securitySchemes"]["ServiceToken"] == {
            "type": "apiKey",
            "in": "header",
            "name": "X-Service-Token",
            "description": "The calling service's own secret, as configured in SERVICE_TOKENS.",
        }
        for path, operations in document["paths"].items():
            for method, operation in operations.items():
                if "/health/" in path:
                    assert "security" not in operation  # the probes carry no credentials
                    continue
                assert operation["security"] == [{"ServiceToken": []}], f"{method} {path}"
                assert {"401", "403"} <= set(operation["responses"]), f"{method} {path}"
        assert all(secret not in openapi.text for secret in TOKENS.values())

    def test_the_request_schemas_do_not_ask_who_is_calling(self, client) -> None:
        schemas = client.get("/openapi.json").json()["components"]["schemas"]

        for name in ("OperationReverseRequest", "OperationAdjustRequest"):
            assert "requested_by" not in schemas[name]["properties"]
