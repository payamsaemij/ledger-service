"""The lifespan with no broker: the service starts, serves and stops.

Kafka is not on the path of a request. With no broker reachable — from
before the start, as after the broker crashed — the event workers are
started for real here and left to fail: they must not delay the start, fail
a request, lose an event, or hold up the shutdown. What waits is in the
outbox, and says so.
"""

import time
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.infrastructure.events.broker import KafkaEventBroker
from app.main import create_app
from tests.api.conftest import SUITE_SETTINGS
from tests.support.api import ACCOUNTS, AUTH, METRICS, RECONCILIATION, as_service
from tests.support.events import ALICES_NUMBER, account_opened
from tests.support.outages import unreachable_broker

#: The real broker adapter, giving up on a connection in well under a second
#: instead of its five: the outage is the same, only shorter.
a_quick_broker = partial(KafkaEventBroker, send_timeout_seconds=1.0, bootstrap_timeout_seconds=0.5)

WAITING = [(None, None)]  # (published_at, abandoned_at): not published, not given up on


def _outbox(maintenance_engine) -> list[tuple]:
    with maintenance_engine.connect() as connection:
        return connection.execute(
            text(
                "SELECT published_at, publish_attempts, last_error, abandoned_at"
                " FROM outbox_events ORDER BY position"
            )
        ).all()


def _wait_for(seconds: float, condition) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.1)
    raise AssertionError(f"not within {seconds}s")


def test_the_service_starts_serves_and_stops_with_no_broker_reachable(
    monkeypatch, uow_factory, maintenance_engine
) -> None:
    monkeypatch.setattr("app.infrastructure.events.runtime.KafkaEventBroker", a_quick_broker)
    settings = SUITE_SETTINGS.model_copy(
        update={
            "events_enabled": True,
            "kafka_bootstrap_servers": unreachable_broker(),
            "outbox_poll_interval_seconds": 0.2,
            "reservation_sweep_enabled": False,
        }
    )

    with TestClient(create_app(settings)) as client:
        # Had the start waited for the broker, it would never have ended.
        assert client.get("/health/live").status_code == 200
        assert client.get("/api/v1/health/ready").status_code == 200

        # An account opens: the ledger holds it now, and has an announcement
        # for the broker that nothing will take.
        AccountLifecycleHandler(uow_factory).handle(
            account_opened(uuid4(), ALICES_NUMBER, occurred_at=datetime.now(UTC))
        )
        held = client.get(f"{ACCOUNTS}/{ALICES_NUMBER}", headers=AUTH)
        assert (held.status_code, held.json()["balance"]) == (200, 0)

        _wait_for(10, lambda: any(row.publish_attempts for row in _outbox(maintenance_engine)))
        rows = _outbox(maintenance_engine)
        assert [(row.published_at, row.abandoned_at) for row in rows] == WAITING
        assert rows[0].publish_attempts >= 1  # tried, and not given up on
        assert "NoBrokersAvailable" in rows[0].last_error

        # The service says what waits, and goes on answering.
        report = client.get(RECONCILIATION, headers=AUTH).json()
        assert report["backlogs"]["outbox_pending"] == 1
        scrape = client.get(METRICS, headers=as_service("prometheus"))
        assert "ledger_outbox_events_pending 1" in scrape.text
        before_exit = time.monotonic()

    assert time.monotonic() - before_exit < 10
    assert [(row.published_at, row.abandoned_at) for row in _outbox(maintenance_engine)] == WAITING
