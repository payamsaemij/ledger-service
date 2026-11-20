"""Health probes via the real app (needs a reachable ledger_db)."""


def test_liveness_returns_200(client) -> None:
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "alive"}


def test_readiness_reports_database_up(client) -> None:
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": "up"}


def test_request_id_is_echoed_and_minted(client) -> None:
    echoed = client.get("/health/live", headers={"X-Request-ID": "trace-12345678"})
    assert echoed.headers["X-Request-ID"] == "trace-12345678"

    minted = client.get("/health/live")
    assert len(minted.headers["X-Request-ID"]) >= 8
