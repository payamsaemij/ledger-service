"""What every test of the API suite sends: the service token, the paths and the requests."""

from tests.support.ledger import ALICE, BOB

#: Test-only; never a real secret (it exists in no deployment).
TEST_SERVICE_TOKEN = "ledger-api-test-service-token-0123456789abcdef"

#: Sent by every authenticated request of this suite.
AUTH = {"X-Service-Token": TEST_SERVICE_TOKEN}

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
