"""The service's own ``/metrics``, read after a request: the standard on the real application.

Beside the metrics every service answers, the ledger counts what it answered
to the services that post operations — each one, by outcome — as the use
case answers, and keeps the count in the application's registry.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient

from app.infrastructure.events import ACCOUNT_EVENTS_TOPIC, LEDGER_EVENTS_TOPIC
from app.infrastructure.instrumentation import DROPPED, FAILED, HANDLED, RETRIED, SENT
from app.main import create_app
from tests.api.conftest import SUITE_SETTINGS
from tests.support.api import AUTH, OPERATIONS, RESERVATIONS, TRANSFER
from tests.support.application_metrics import APPLICATION_METRICS, SERIES
from tests.support.ledger import ALICE, BOB, FEE
from tests.support.metrics import assert_beside_the_standard, sample, samples
from tests.support.world import open_world

LIVE = "/health/live"
READY = "/api/v1/health/ready"


def _own(client) -> tuple[dict[str, float | None], str]:
    """What a scrape reads of the ledger's own metric, by outcome, and the whole answer."""
    body = client.get("/metrics").text
    counted = {outcome: sample(body, "ledger_posting_operations", outcome=outcome) for outcome in SERIES}
    return counted, body


def test_the_service_answers_the_standard_metrics(client) -> None:
    client.get(LIVE)
    client.get(READY)
    answer = client.get("/metrics")
    assert answer.status_code == 200
    assert answer.headers["content-type"].startswith("text/plain;")

    body = answer.text
    assert_beside_the_standard(body, APPLICATION_METRICS)
    assert sample(body, "http_requests", method="GET", route=LIVE, status="2xx") >= 1
    # The readiness probe asked the database: its statement was timed.
    assert sample(body, "db_statement_duration_seconds", kind="select") >= 1
    assert not any(labels.get("route") == "/metrics" for _, labels, _ in samples(body))


def test_every_outcome_has_its_series_at_zero_before_anything_was_answered() -> None:
    """An absent series must never be mistaken for zero. The suite's application has
    answered other tests' requests already, so this reads one started afresh."""
    with TestClient(create_app(SUITE_SETTINGS)) as fresh:
        counted, body = _own(fresh)

    assert set(counted.values()) == {0}
    assert sample(body, "ledger_posting_operations", outcome="NOT_AN_OUTCOME") is None


def test_every_series_of_its_kafka_topics_is_at_zero_before_any_event_was_sent() -> None:
    """The ledger publishes to one topic and reads from another: each outcome of each is in the
    first scrape, at zero — a first failure shows its first rise to a rate then."""
    with TestClient(create_app(SUITE_SETTINGS)) as fresh:
        body = fresh.get("/metrics").text

    sent = {
        outcome: sample(body, "kafka_producer_messages", topic=LEDGER_EVENTS_TOPIC, outcome=outcome)
        for outcome in (SENT, FAILED)
    }
    delivered = {
        outcome: sample(
            body, "kafka_consumer_deliveries", topic=ACCOUNT_EVENTS_TOPIC, outcome=outcome
        )
        for outcome in (HANDLED, RETRIED, DROPPED)
    }
    assert set(sent.values()) == set(delivered.values()) == {0}
    # And of no topic it does not have.
    assert not any(
        labels["topic"] not in (LEDGER_EVENTS_TOPIC, ACCOUNT_EVENTS_TOPIC)
        for name, labels, _ in samples(body)
        if name.startswith("kafka_")
    )


#: A reversal of the transfer every test posts, and an adjustment giving its fee back.
REVERSAL = {"operation_id": "transfer-42:reverse", "reason": "sent twice"}
ADJUSTMENT = {
    "operation_id": "transfer-43:adjust",
    "reason": "the fee was waived",
    "lines": [
        {"account_reference": str(ALICE), "direction": "CREDIT", "amount": 25},
        {"account_reference": str(FEE), "direction": "DEBIT", "amount": 25},
    ],
}
#: A hold of 100 on Alice, taken for an hour, and the entry that captures it.
HOLD = {
    "operation_id": f"hold-{uuid4()}",
    "account_reference": str(ALICE),
    "amount": 100,
    "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    "reason": "card authorisation",
    "reference": "transfer-9",
}
CAPTURE = {
    "lines": [
        {"account_reference": str(ALICE), "direction": "DEBIT", "amount": 100},
        {"account_reference": str(BOB), "direction": "CREDIT", "amount": 100},
    ]
}


def test_every_endpoint_that_answers_a_posting_counts_it(client, uow_factory) -> None:
    """The transfer endpoint, the two corrections and a capture: each hands its use case the counters."""
    open_world(uow_factory)
    before, _ = _own(client)
    entry = TRANSFER["operation_id"]
    another = {**TRANSFER, "operation_id": "transfer-43:execute"}

    def post(path: str, body: dict, *, answer: str = "result") -> str:
        return client.post(path, json=body, headers=AUTH).json()[answer]

    assert post(OPERATIONS, TRANSFER) == "POSTED"
    # Written once; then answered from the record.
    assert post(f"{OPERATIONS}/{entry}/reverse", REVERSAL) == "POSTED"
    assert post(f"{OPERATIONS}/{entry}/reverse", REVERSAL) == "DUPLICATE"
    assert post(OPERATIONS, another) == "POSTED"
    assert post(f"{OPERATIONS}/{another['operation_id']}/adjust", ADJUSTMENT) == "POSTED"
    # A hold is not a posting; the entry that captures it is one.
    hold = client.post(RESERVATIONS, json=HOLD, headers=AUTH).json()
    capture = f"{RESERVATIONS}/{hold['reservation_id']}/capture"
    assert post(capture, CAPTURE, answer="verdict") == "POSTED"
    assert post(capture, CAPTURE, answer="verdict") == "DUPLICATE"

    after, _ = _own(client)
    assert after["POSTED"] - before["POSTED"] == 5  # two transfers, a reversal, an adjustment, a capture
    assert after["DUPLICATE"] - before["DUPLICATE"] == 2
    assert after["INSUFFICIENT_FUNDS"] - before["INSUFFICIENT_FUNDS"] == 0
    assert after["ACCOUNT_INELIGIBLE"] - before["ACCOUNT_INELIGIBLE"] == 0
    assert after["other"] - before["other"] == 0


def test_what_the_ledger_answered_is_counted_as_it_answered(client, uow_factory) -> None:
    open_world(uow_factory)
    before, _ = _own(client)

    def answered(request: dict) -> str:
        return client.post(OPERATIONS, json=request, headers=AUTH).json()["result"]

    # A transfer that posts; the same one sent again, answered from the record.
    assert answered(TRANSFER) == "POSTED"
    assert answered(TRANSFER) == "DUPLICATE"
    # A valid transfer the state of an account refuses: an outcome, not an error.
    too_big = {**TRANSFER, "operation_id": "transfer-43:execute", "amount": 10_000_000}
    assert answered(too_big) == "INSUFFICIENT_FUNDS"
    # A used operation id sent with another request: refused before anything
    # is recorded. The HTTP metric counts the ``4xx``; the ledger's own counts nothing.
    assert client.post(OPERATIONS, json={**TRANSFER, "amount": 200}, headers=AUTH).status_code == 422

    # The suite's application is one for every test: what it counted before is
    # other tests', so this reads how much each outcome moved.
    after, body = _own(client)
    assert after["POSTED"] - before["POSTED"] == 1
    assert after["DUPLICATE"] - before["DUPLICATE"] == 1
    assert after["INSUFFICIENT_FUNDS"] - before["INSUFFICIENT_FUNDS"] == 1
    assert after["ACCOUNT_INELIGIBLE"] - before["ACCOUNT_INELIGIBLE"] == 0
    assert after["other"] - before["other"] == 0
    assert sample(body, "http_requests", method="POST", route=OPERATIONS, status="4xx") >= 1
    assert sample(body, "http_requests", method="POST", route=OPERATIONS, status="5xx") is None
