"""The lifespan's reconciliation.

It runs before the service answers and then every interval — and never gets
in the way of the service starting.
"""

import logging
import time

import pytest
from fastapi.testclient import TestClient

from app import main
from app.application.ledger.maintenance.reconcile import BALANCE_PROJECTION, TRIAL_BALANCE
from app.infrastructure.http.correlation import current_request_id
from app.main import SERVICE_NAME, create_app
from tests.api.conftest import SUITE_SETTINGS
from tests.support.api import AUTH, METRICS, RECONCILIATION
from tests.support.ledger import ALICE
from tests.support.logging import hearing, lines_of, read
from tests.support.schema import write
from tests.support.world import open_world

TASK = "ledger-reconciliation"


def _settings(**changes):
    return SUITE_SETTINGS.model_copy(
        update={"reservation_sweep_enabled": False, "events_enabled": False, **changes}
    )


def _drift(engine) -> None:
    write(
        engine, "UPDATE ledger_accounts SET balance = 500 WHERE reference = :r", {"r": str(ALICE)}
    )


def test_the_ledger_is_reconciled_before_the_service_answers(
    uow_factory, maintenance_engine
) -> None:
    open_world(uow_factory)
    _drift(maintenance_engine)

    with TestClient(create_app(_settings(reconciliation_interval_seconds=3600))) as client:
        state = client.app.state.reconciliation

        assert state.failed_runs == 0
        assert [finding.check for finding in state.report.broken] == [
            BALANCE_PROJECTION,
            TRIAL_BALANCE,
        ]
        assert (
            f'ledger_reconciliation_violations{{check="{BALANCE_PROJECTION}"}} 1'
            in client.get(METRICS, headers=AUTH).text
        )


def test_it_runs_again_every_interval(uow_factory) -> None:
    open_world(uow_factory)
    with TestClient(create_app(_settings(reconciliation_interval_seconds=0.2))) as client:
        state = client.app.state.reconciliation
        first_ran_at = state.report.started_at
        deadline = time.monotonic() + 10
        while state.report.started_at == first_ran_at and time.monotonic() < deadline:
            time.sleep(0.05)

        assert state.report.started_at > first_ran_at
        assert state.report.consistent


def test_with_the_periodic_pass_switched_off_nothing_runs_until_an_operator_asks(
    uow_factory, maintenance_engine
) -> None:
    open_world(uow_factory)
    _drift(maintenance_engine)
    with (
        hearing(SERVICE_NAME, current_request_id) as sink,
        TestClient(create_app(_settings(reconciliation_enabled=False))) as client,
    ):
        state = client.app.state.reconciliation
        assert state.report is None
        assert (
            "ledger_reconciliation_last_run_timestamp_seconds"
            not in client.get(METRICS, headers=AUTH).text
        )

        response = client.get(RECONCILIATION, headers=AUTH)

        assert response.status_code == 200
        assert response.json()["consistent"] is False
        assert state.report is not None
    # Nothing ran in the background, so nothing says that it stopped.
    assert lines_of(read(sink.getvalue()), "reconciliation stopped") == []


def test_a_first_run_that_fails_does_not_keep_the_service_from_starting(
    uow_factory, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    open_world(uow_factory)

    class Unreachable:
        """The ledger's records, with the database unreachable: every question fails."""

        def __init__(self, *args, **kwargs) -> None:
            pass

        def __getattr__(self, question):
            raise ConnectionError("the database is down")

    monkeypatch.setattr(main, "SqlAlchemyReconciliationQueries", Unreachable)
    with caplog.at_level(logging.ERROR, logger="app.main"):
        with TestClient(create_app(_settings(reconciliation_interval_seconds=3600))) as client:
            assert client.get("/health/live").status_code == 200
            assert client.app.state.reconciliation.failed_runs == 1
            # The metrics still answer, and say that no reconciliation could run.
            assert (
                "ledger_reconciliation_failed_runs_total 1"
                in client.get(METRICS, headers=AUTH).text
            )
            assert "ledger_reconciliation_violations" not in client.get(METRICS, headers=AUTH).text

    assert "the first reconciliation could not run" in caplog.text


def test_reconciliation_stops_before_the_database_connections_go(uow_factory) -> None:
    open_world(uow_factory)
    with (
        hearing(SERVICE_NAME, current_request_id) as sink,
        TestClient(create_app(_settings())) as client,
    ):
        assert client.get("/health/live").status_code == 200

    said = [line["message"] for line in read(sink.getvalue())]
    assert said.index("reconciliation stopped") < said.index("database connections disposed")
