"""What every test of the API suite sends: the service token and the paths."""

#: Test-only; never a real secret (it exists in no deployment).
TEST_SERVICE_TOKEN = "ledger-api-test-service-token-0123456789abcdef"

#: Sent by every authenticated request of this suite.
AUTH = {"X-Service-Token": TEST_SERVICE_TOKEN}

ACCOUNTS = "/api/v1/accounts"
OPERATIONS = "/api/v1/operations"
RESERVATIONS = "/api/v1/reservations"
