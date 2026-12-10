"""The lifespan: what the application does before it answers, and the event workers.

Two things are pinned here. First, what a start leaves behind: the ledger's
own accounts, which every other account is posted against — no endpoint
opens them, and nothing else does. Second, the event workers, started and
stopped with the application. The suites run with ``EVENTS_ENABLED`` off,
so no test joins the service's own consumer group. The Kafka runtime is
replaced by a recorder: what is pinned is that the application starts it
only when events are enabled, and stops it — before its database engine —
on shutdown.
"""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.application.ledger.commands.post_journal import PostJournalHandler
from app.infrastructure.events.consumer import LagSample
from app.main import create_app
from tests.api.conftest import SUITE_SETTINGS, TEST_DB_NAME
from tests.support.api import ACCOUNTS, AUTH, METRICS, OPERATIONS, TRANSFER
from tests.support.database import count, empty_all_tables
from tests.support.ledger import ALICE, BOB, FEE
from tests.support.world import fund, provision, unfunded


class FakeRuntime:
    def __init__(self, timeline: list) -> None:
        self._timeline = timeline

    async def stop(self) -> None:
        self._timeline.append("events stopped")


def _engine_that_reports_its_disposal(monkeypatch, timeline: list) -> None:
    from app import main

    create_engine = main.create_db_engine

    def create_and_watch(settings):
        engine = create_engine(settings)
        dispose = engine.dispose

        def reporting_dispose() -> None:
            timeline.append("engine disposed")
            dispose()

        engine.dispose = reporting_dispose
        return engine

    monkeypatch.setattr(main, "create_db_engine", create_and_watch)


def _start() -> TestClient:
    """The application as deployed, without the periodic sweep: the lifespan alone."""
    settings = SUITE_SETTINGS.model_copy(update={"reservation_sweep_enabled": False})
    return TestClient(create_app(settings))


def _balance(client: TestClient, account) -> int:
    response = client.get(f"{ACCOUNTS}/{account}/balance", headers=AUTH)
    assert response.status_code == 200
    return response.json()["balance"]


def _account_rows(engine: Engine) -> list[tuple]:
    """Every account row as the database keeps it: to compare a before with an after."""
    columns = (
        "reference, control_code, normal_balance, currency, balance, reserved, min_balance,"
        " status, bank_account_id, status_changed_at, version, created_at, updated_at"
    )
    with engine.connect() as connection:
        return connection.execute(
            text(f"SELECT {columns} FROM ledger_accounts ORDER BY reference")
        ).all()


class TestWhatAStartLeavesBehind:
    @pytest.mark.parametrize(
        ("reference", "control_code", "normal_balance"),
        [
            ("CASH", "1100", "DEBIT"),
            ("LOANS", "1200", "DEBIT"),
            ("EXTERNAL-SETTLEMENT", "2300", "CREDIT"),
            ("FEE-INCOME", "4100", "CREDIT"),
            ("INTEREST-INCOME", "4200", "CREDIT"),
        ],
        ids=["cash", "loans", "settlements in transit", "fee income", "interest income"],
    )
    def test_the_own_accounts_are_there_before_the_first_request(
        self, maintenance_engine, reference, control_code, normal_balance
    ) -> None:
        """A database nobody has written to: every account the others are posted against."""
        empty_all_tables(maintenance_engine, TEST_DB_NAME)

        with _start() as client:
            response = client.get(f"{ACCOUNTS}/{reference}", headers=AUTH)

        assert response.status_code == 200
        assert response.json() == {
            "account_reference": reference,
            "control_code": control_code,
            "normal_balance": normal_balance,
            "currency": "IRR",
            "balance": 0,
            "reserved": 0,
            "available_balance": 0,
            "status": "ACTIVE",
            "bank_account_id": None,
        }

    def test_the_first_operation_that_needs_one_finds_it(self, uow_factory, maintenance_engine) -> None:
        """Nobody opened an account by hand: the service opened its own, and the
        first transfer that pays a fee finds the account the fee goes to."""
        empty_all_tables(maintenance_engine, TEST_DB_NAME)

        with _start() as client:
            provision(uow_factory, *unfunded(ALICE, BOB))  # what Account Service's events do
            fund(lambda: PostJournalHandler(uow_factory()), {ALICE: 1_000})  # and a deposit

            response = client.post(OPERATIONS, json=TRANSFER, headers=AUTH)

            assert response.status_code == 200
            assert response.json()["result"] == "POSTED"
            assert _balance(client, FEE) == 25

    def test_a_second_start_opens_nothing_and_resets_nothing(self, uow_factory, maintenance_engine) -> None:
        """Another instance starting beside the first, or the same one starting again."""
        with _start() as client:
            provision(uow_factory, *unfunded(ALICE, BOB))
            fund(lambda: PostJournalHandler(uow_factory()), {ALICE: 1_000})
            assert client.post(OPERATIONS, json=TRANSFER, headers=AUTH).json()["result"] == "POSTED"
            before = _account_rows(maintenance_engine)

        with _start() as client:
            assert _account_rows(maintenance_engine) == before  # not one row rewritten
            assert (_balance(client, ALICE), _balance(client, FEE)) == (875, 25)
            assert count(maintenance_engine, "ledger_accounts") == 7  # two customers, five own
            assert count(maintenance_engine, "journal_entries") == 2  # the deposit, the transfer


def test_the_event_workers_start_with_the_app_and_stop_before_its_engine(monkeypatch) -> None:
    timeline, started = [], []

    def record(settings, session_factory, *, tracing, instrumentation):
        started.append((settings, session_factory, tracing, instrumentation))
        return FakeRuntime(timeline)

    monkeypatch.setattr("app.main.start_events_runtime", record)
    _engine_that_reports_its_disposal(monkeypatch, timeline)
    settings = SUITE_SETTINGS.model_copy(
        update={"events_enabled": True, "reservation_sweep_enabled": False}
    )
    application = create_app(settings)

    with TestClient(application) as client:
        assert client.get("/health/live").status_code == 200
        assert len(started) == 1

    # The workers open units of work: both are down before the engine goes.
    assert timeline == ["events stopped", "engine disposed"]
    started_settings, started_session_factory, started_tracing, started_metrics = started[0]
    assert started_settings is settings
    # Each message the consumer delivers is a span of the application's tracing.
    assert started_tracing is application.state.tracing
    # And what Kafka answered of each send, and of each delivery, is told to its instrumentation.
    assert started_metrics is application.state.instrumentation


def test_the_consumer_lag_reaches_the_metrics(monkeypatch) -> None:
    """Only the consumer thread can measure its lag; the metrics read what it measured."""

    class MeasuringRuntime(FakeRuntime):
        @property
        def lag(self) -> LagSample:
            return LagSample(messages=150, sampled_at=datetime.now(UTC))

    monkeypatch.setattr(
        "app.main.start_events_runtime",
        lambda settings, session_factory, *, tracing, instrumentation: MeasuringRuntime([]),
    )
    settings = SUITE_SETTINGS.model_copy(
        update={
            "events_enabled": True,
            "reservation_sweep_enabled": False,
            "reconciliation_enabled": False,
        }
    )

    with TestClient(create_app(settings)) as client:
        scrape = client.get(METRICS, headers=AUTH).text

    assert "ledger_kafka_consumer_lag 150" in scrape
    assert "ledger_kafka_consumer_lag_timestamp_seconds " in scrape


def test_the_event_workers_stay_off_when_events_are_disabled(monkeypatch) -> None:
    def must_not_start(settings, session_factory):
        raise AssertionError("the event workers started although events are disabled")

    monkeypatch.setattr("app.main.start_events_runtime", must_not_start)
    settings = SUITE_SETTINGS.model_copy(update={"reservation_sweep_enabled": False})
    assert settings.events_enabled is False

    with TestClient(create_app(settings)) as client:
        assert client.get("/health/live").status_code == 200
