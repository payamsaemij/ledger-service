"""The metrics endpoint through the real application.

The endpoint exports what the service remembers — its last reconciliation
report, the consumer's lag, its database pool — in the Prometheus text
format. Nothing is computed for a scrape, so the numbers are only as fresh
as the last reconciliation, and the endpoint does not need the database to
answer.
"""

import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.application.ledger.events.ports import Failure
from app.application.ledger.maintenance.reconcile import (
    BALANCE_PROJECTION,
    CHECKS,
    TRIAL_BALANCE,
)
from app.infrastructure.db.repositories.dead_letter_event import SqlAlchemyDeadLetterStore
from app.infrastructure.db.repositories.outbox_event import SqlAlchemyEventOutbox
from app.main import create_app
from tests.api.conftest import SUITE_SETTINGS
from tests.support.api import AUTH, METRICS, OPERATIONS, RECONCILIATION, TRANSFER
from tests.support.events import at, given_up_on
from tests.support.ledger import ALICE
from tests.support.schema import write
from tests.support.world import open_world

#: Everything the endpoint exports while no consumer is running.
EXPORTED = {
    "ledger_reconciliation_failed_runs_total",
    "ledger_reconciliation_violations",
    "ledger_reconciliation_last_run_timestamp_seconds",
    "ledger_reconciliation_last_run_duration_seconds",
    "ledger_posting_operations_total",
    "ledger_accounts",
    "ledger_journal_entries",
    "ledger_outbox_events_pending",
    "ledger_outbox_events_pending_for_seconds",
    "ledger_outbox_events_abandoned",
    "ledger_outbox_events_published_after_retry_total",
    "ledger_dead_letters_waiting",
    "ledger_dead_letters_waiting_for_seconds",
    "ledger_dead_letters_replayed_total",
    "ledger_deferred_account_events_waiting",
    "ledger_deferred_account_events_waiting_for_seconds",
    "ledger_in_transit_balance",
    "ledger_external_transfers_posted",
    "ledger_db_pool_connections",
}


def _scrape(client) -> dict[str, float]:
    """The series of one scrape: ``name{labels}`` or ``name``, and its value."""
    response = client.get(METRICS, headers=AUTH)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    series = {}
    for line in response.text.splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.rpartition(" ")
            series[name] = float(value)
    return series


def _reconciled(client) -> dict[str, float]:
    """A scrape after a reconciliation: the metrics read the last one."""
    assert client.get(RECONCILIATION, headers=AUTH).status_code == 200
    return _scrape(client)


def _violations(series: dict[str, float], check: str) -> float:
    return series[f'ledger_reconciliation_violations{{check="{check}"}}']


class TestAuthentication:
    @pytest.mark.parametrize(
        "headers", [{}, {"X-Service-Token": "not-the-token"}], ids=["no token", "a wrong token"]
    )
    def test_it_refuses_a_call_it_cannot_trust(self, client, headers) -> None:
        response = client.get(METRICS, headers=headers)

        assert response.status_code == 401
        assert response.json() == {"detail": "invalid or missing service token"}


def test_every_metric_is_declared_with_its_help_and_its_type(client, uow_factory) -> None:
    open_world(uow_factory)

    lines = client.get(METRICS, headers=AUTH).text.splitlines()
    declared = [line.split()[2] for line in lines if line.startswith("# TYPE")]

    assert {name.split("{")[0] for name in _scrape(client)} == set(declared)
    assert len(declared) == len(set(declared))
    for name in declared:
        types = [line for line in lines if line.startswith(f"# TYPE {name} ")]
        helps = [line for line in lines if line.startswith(f"# HELP {name} ")]
        assert len(types) == len(helps) == 1
        assert helps[0][len(f"# HELP {name} ") :].strip()  # said in words
        assert types[0].split()[3] in {"gauge", "counter"}
        assert lines.index(helps[0]) == lines.index(types[0]) - 1  # what it measures, then its type


def test_a_healthy_ledger_exports_no_violation_and_what_it_holds(client, uow_factory) -> None:
    open_world(uow_factory)
    asked_at = time.time()

    series = _reconciled(client)

    assert {name.split("{")[0] for name in series} == EXPORTED
    assert all(_violations(series, check) == 0 for check in CHECKS)
    assert series['ledger_posting_operations_total{outcome="POSTED"}'] == 1  # the funding entry
    assert series['ledger_posting_operations_total{outcome="INSUFFICIENT_FUNDS"}'] == 0
    assert series['ledger_posting_operations_total{outcome="ACCOUNT_INELIGIBLE"}'] == 0
    assert (series["ledger_accounts"], series["ledger_journal_entries"]) == (7, 1)
    assert series["ledger_outbox_events_pending"] == 0
    assert asked_at <= series["ledger_reconciliation_last_run_timestamp_seconds"] <= time.time()
    assert series["ledger_reconciliation_last_run_duration_seconds"] >= 0


def test_a_broken_rule_is_exported_under_its_check(client, uow_factory, maintenance_engine) -> None:
    open_world(uow_factory)
    write(
        maintenance_engine,
        "UPDATE ledger_accounts SET balance = 500 WHERE reference = :r",
        {"r": str(ALICE)},
    )

    series = _reconciled(client)

    assert _violations(series, BALANCE_PROJECTION) == 1
    assert _violations(series, TRIAL_BALANCE) == 1
    assert all(
        _violations(series, check) == 0
        for check in CHECKS
        if check not in (BALANCE_PROJECTION, TRIAL_BALANCE)
    )


def test_a_refused_posting_is_exported_under_its_reason(client, uow_factory) -> None:
    open_world(uow_factory)
    too_big = client.post(OPERATIONS, json={**TRANSFER, "amount": 10_000_000}, headers=AUTH)
    assert too_big.json()["result"] == "INSUFFICIENT_FUNDS"

    series = _reconciled(client)

    assert series['ledger_posting_operations_total{outcome="POSTED"}'] == 1  # the funding entry
    assert series['ledger_posting_operations_total{outcome="INSUFFICIENT_FUNDS"}'] == 1


def test_what_waits_is_exported(client, uow_factory, session_factory) -> None:
    open_world(uow_factory)
    with uow_factory() as uow:
        uow.events.record("ledger.account.closing", uuid4(), {})
        uow.events.record("ledger.account.closing", uuid4(), {})
        uow.deferred.add(uuid4(), account_id=uuid4(), occurred_at=at(0), payload={})
        uow.commit()
    outbox = SqlAlchemyEventOutbox(session_factory)
    (abandoned, _) = outbox.fetch_unpublished(10)
    outbox.abandon(abandoned.event_id, "the broker refused the record")
    SqlAlchemyDeadLetterStore(session_factory).record(
        given_up_on("not json", failure=Failure.RETRIES_EXHAUSTED, reason="why")
    )

    series = _reconciled(client)

    assert (series["ledger_outbox_events_pending"], series["ledger_outbox_events_abandoned"]) == (
        1,
        1,
    )
    assert series['ledger_dead_letters_waiting{failure="RETRIES_EXHAUSTED"}'] == 1
    assert series['ledger_dead_letters_waiting{failure="UNPROCESSABLE"}'] == 0
    assert series["ledger_dead_letters_waiting_for_seconds"] < 60
    assert series["ledger_deferred_account_events_waiting"] == 1


def test_money_sent_out_through_a_rail_is_exported_as_in_transit(client, uow_factory) -> None:
    open_world(uow_factory)
    sent = client.post(
        OPERATIONS,
        json={
            **TRANSFER,
            "operation_id": "transfer-43:execute",
            "type": "EXTERNAL_TRANSFER",
            "amount": 500,
            "fee": 0,
        },
        headers=AUTH,
    )
    assert sent.json()["result"] == "POSTED"

    series = _reconciled(client)

    assert (series["ledger_in_transit_balance"], series["ledger_external_transfers_posted"]) == (
        500,
        1,
    )


def test_the_numbers_are_only_as_fresh_as_the_last_reconciliation(client, uow_factory) -> None:
    open_world(uow_factory)
    assert _reconciled(client)["ledger_journal_entries"] == 1

    posted = client.post(OPERATIONS, json=TRANSFER, headers=AUTH)  # nothing reconciles this
    assert posted.json()["result"] == "POSTED"

    assert _scrape(client)["ledger_journal_entries"] == 1  # still what the last run found
    assert _reconciled(client)["ledger_journal_entries"] == 2


def test_the_consumer_lag_is_exported_only_while_the_consumer_runs(client, uow_factory) -> None:
    """This suite runs with the event workers off, so no lag was ever measured."""
    open_world(uow_factory)

    assert not [
        name for name in _reconciled(client) if name.startswith("ledger_kafka_consumer_lag")
    ]


def test_the_database_pool_is_exported(client, uow_factory) -> None:
    open_world(uow_factory)

    series = _scrape(client)

    idle = series['ledger_db_pool_connections{state="idle"}']
    checked_out = series['ledger_db_pool_connections{state="checked_out"}']
    assert idle >= 0 and checked_out >= 0
    assert idle + checked_out >= 1  # the pool has at least one connection by now


def test_before_any_reconciliation_ran_only_what_needs_none_is_exported(uow_factory) -> None:
    open_world(uow_factory)
    settings = SUITE_SETTINGS.model_copy(
        update={"reservation_sweep_enabled": False, "reconciliation_enabled": False}
    )

    with TestClient(create_app(settings)) as quiet:
        series = _scrape(quiet)

    assert set(series) == {
        "ledger_reconciliation_failed_runs_total",
        'ledger_db_pool_connections{state="idle"}',
        'ledger_db_pool_connections{state="checked_out"}',
    }
