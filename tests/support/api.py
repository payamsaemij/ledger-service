"""What every test of the API suite sends: the calling services, the paths and the requests."""

import json

from app.application.ledger.authorization import Scope
from tests.support.ledger import ALICE, BOB


def _token(service: str) -> str:
    """Test-only; never a real secret (it exists in no deployment)."""
    return f"ledger-api-test-{service}-secret-0123456789abcdef-0123456789"


#: The services the test ledger knows, and what each may do. A service proves
#: what it is with its own secret, and may do what its scopes say — nothing else.
SCOPES = {
    "back-office": frozenset(Scope),
    "transfer-service": frozenset(
        {
            Scope.ACCOUNTS_READ,
            Scope.OPERATIONS_READ,
            Scope.TRANSFERS_WRITE,
            Scope.RESERVATIONS_READ,
            Scope.RESERVATIONS_WRITE,
            Scope.CORRECTIONS_WRITE,
        }
    ),
    "lending-service": frozenset(
        {Scope.ACCOUNTS_READ, Scope.OPERATIONS_READ, Scope.LOANS_WRITE, Scope.CORRECTIONS_WRITE}
    ),
    #: May correct, and may post no operation at all.
    "auditor": frozenset({Scope.OPERATIONS_READ, Scope.CORRECTIONS_WRITE}),
    #: Reads accounts and statements; may do nothing else.
    "statement-reader": frozenset({Scope.ACCOUNTS_READ}),
    #: A scraper: the metrics, and nothing else.
    "prometheus": frozenset({Scope.METRICS_READ}),
}
TOKENS = {name: _token(name) for name in SCOPES}

#: What the application is configured with, as the environment carries it.
SERVICE_TOKENS = json.dumps(
    {
        name: {"token": TOKENS[name], "scopes": sorted(scope.value for scope in scopes)}
        for name, scopes in SCOPES.items()
    }
)


def as_service(name: str) -> dict[str, str]:
    """The headers of a request from the service ``name``."""
    return {"X-Service-Token": TOKENS[name]}


#: Sent by the tests that do not test who is calling: a service allowed everything.
AUTH = as_service("back-office")

ACCOUNTS = "/api/v1/accounts"
OPERATIONS = "/api/v1/operations"
RESERVATIONS = "/api/v1/reservations"
#: The operator surface: the ledger checked against itself, its event delivery,
#: and the Prometheus metrics.
RECONCILIATION = "/api/v1/reconciliation"
EVENTS = "/api/v1/events"
METRICS = "/api/v1/metrics"

#: The request every posting test starts from: Alice pays Bob 100 and a fee
#: of 25, under the id Transfer Service mints for that transfer.
TRANSFER = {
    "operation_id": "transfer-42:execute",
    "type": "TRANSFER",
    "source_account_reference": str(ALICE),
    "destination_account_reference": str(BOB),
    "amount": 100,
    "fee": 25,
}
