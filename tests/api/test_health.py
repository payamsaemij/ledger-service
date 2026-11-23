"""Health probes via the real app — and open to everyone, token or not.

The container health check carries no credentials, so the probes must stay
reachable without the service token (at the root and under /api/v1)."""


def test_liveness_returns_200_without_a_token(client) -> None:
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "alive"}


def test_readiness_reports_database_up(client) -> None:
    response = client.get("/api/v1/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": "up"}


def test_request_id_is_echoed_and_minted(client) -> None:
    echoed = client.get("/health/live", headers={"X-Request-ID": "trace-12345678"})
    assert echoed.headers["X-Request-ID"] == "trace-12345678"

    minted = client.get("/health/live")
    assert len(minted.headers["X-Request-ID"]) >= 8
