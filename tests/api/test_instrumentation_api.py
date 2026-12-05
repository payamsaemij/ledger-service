"""The service's own ``/metrics``, read after a request: the standard on the real application.

The ledger keeps its business metrics under ``/api/v1/metrics``, behind the
service token. They are not this endpoint's: what Prometheus reads of every
service alike is technical, and open on the loopback.
"""

from tests.support.metrics import assert_beside_the_standard, sample, samples

LIVE = "/health/live"
READY = "/api/v1/health/ready"


def test_the_service_answers_the_standard_metrics(client) -> None:
    client.get(LIVE)
    client.get(READY)
    answer = client.get("/metrics")
    assert answer.status_code == 200
    assert answer.headers["content-type"].startswith("text/plain;")

    body = answer.text
    assert_beside_the_standard(body)
    assert sample(body, "http_requests", method="GET", route=LIVE, status="2xx") >= 1
    # The readiness probe asked the database: its statement was timed.
    assert sample(body, "db_statement_duration_seconds", kind="select") >= 1
    assert not any(labels.get("route") == "/metrics" for _, labels, _ in samples(body))
