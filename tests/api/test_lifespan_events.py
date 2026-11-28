"""The lifespan and the event workers: started and stopped with the application.

The suites run with ``EVENTS_ENABLED`` off, so no test joins the service's
own consumer group. The Kafka runtime is replaced by a recorder here: what
is pinned is that the application starts it only when events are enabled,
and stops it — before its database engine — on shutdown.
"""

from fastapi.testclient import TestClient

from app.main import create_app
from tests.api.conftest import SUITE_SETTINGS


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


def test_the_event_workers_start_with_the_app_and_stop_before_its_engine(monkeypatch) -> None:
    timeline, started = [], []
    monkeypatch.setattr(
        "app.main.start_events_runtime",
        lambda settings, session_factory: started.append((settings, session_factory))
        or FakeRuntime(timeline),
    )
    _engine_that_reports_its_disposal(monkeypatch, timeline)
    settings = SUITE_SETTINGS.model_copy(
        update={"events_enabled": True, "reservation_sweep_enabled": False}
    )

    with TestClient(create_app(settings)) as client:
        assert client.get("/health/live").status_code == 200
        assert len(started) == 1

    # The workers open units of work: both are down before the engine goes.
    assert timeline == ["events stopped", "engine disposed"]
    started_settings, started_session_factory = started[0]
    assert started_settings is settings


def test_the_event_workers_stay_off_when_events_are_disabled(monkeypatch) -> None:
    def must_not_start(settings, session_factory):
        raise AssertionError("the event workers started although events are disabled")

    monkeypatch.setattr("app.main.start_events_runtime", must_not_start)
    settings = SUITE_SETTINGS.model_copy(update={"reservation_sweep_enabled": False})
    assert settings.events_enabled is False

    with TestClient(create_app(settings)) as client:
        assert client.get("/health/live").status_code == 200
