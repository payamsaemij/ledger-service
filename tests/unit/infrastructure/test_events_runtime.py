"""The events runtime: what the lifespan starts, and how it stops it.

The Kafka classes are replaced by recorders, so these tests pin the wiring
— which topic, which group, which handler, and in what order everything
stops — without a broker. The broker itself is covered by the real-broker
integration test.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime

import pytest

from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.infrastructure.config import Settings
from app.infrastructure.db.repositories.dead_letter_event import SqlAlchemyDeadLetterStore
from app.infrastructure.db.repositories.outbox_event import SqlAlchemyEventOutbox
from app.infrastructure.events import (
    ACCOUNT_EVENTS_CONSUMER_GROUP,
    ACCOUNT_EVENTS_TOPIC,
    LEDGER_EVENTS_TOPIC,
    runtime,
)
from app.infrastructure.events.consumer import LagSample, behind_the_end
from app.infrastructure.instrumentation import Instrumentation
from tests.support.tracing import Kept

PUBLISHER = "ledger-outbox-publisher"
STARTED = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _settings() -> Settings:
    return Settings(
        ledger_db_password="not-a-database-test",
        service_tokens=json.dumps(
            {
                "events-runtime-test": {
                    "token": "events-runtime-test-service-token-0123456789",
                    "scopes": ["metrics:read"],
                }
            }
        ),
        kafka_bootstrap_servers="127.0.0.1:29092",
        # Long enough that no batch is published before the test stops the runtime.
        outbox_poll_interval_seconds=3600,
    )


class Recorder:
    """Stands in for a Kafka object the runtime builds, noting what is done to it."""

    def __init__(self, *args, timeline: list, **kwargs) -> None:
        self.args, self.kwargs = args, kwargs
        self.timeline = timeline

    def start(self) -> None:
        self.timeline.append(f"{self.name} started")

    def stop(self) -> None:
        # Called on the event loop: is the publisher task still running?
        publisher = [task for task in asyncio.all_tasks() if task.get_name() == PUBLISHER]
        self.timeline.append(f"consumer stop requested (publisher {'running' if publisher else 'stopped'})")

    def join(self, timeout: float | None = None) -> None:
        self.timeline.append(f"consumer joined after at most {timeout:.0f}s")

    def is_alive(self) -> bool:
        return False

    def close(self) -> None:
        self.timeline.append("broker closed")


class MeasuringConsumer(Recorder):
    @property
    def lag(self) -> LagSample:
        return LagSample(messages=150, sampled_at=STARTED)


class StillRunningConsumer(Recorder):
    def is_alive(self) -> bool:
        return True


def _installed(monkeypatch, consumer_type=Recorder) -> tuple[list, dict[str, Recorder]]:
    """Replace the Kafka classes with recorders; returns the timeline and what was built."""
    timeline: list = []
    built: dict[str, Recorder] = {}

    def consumer(**kwargs) -> Recorder:
        built["consumer"] = consumer_type(**kwargs, timeline=timeline)
        built["consumer"].name = "consumer"
        return built["consumer"]

    def broker(bootstrap_servers: str, **kwargs) -> Recorder:
        built["broker"] = Recorder(bootstrap_servers, timeline=timeline, **kwargs)
        built["broker"].name = "broker"
        return built["broker"]

    monkeypatch.setattr(runtime, "EventConsumerThread", consumer)
    monkeypatch.setattr(runtime, "KafkaEventBroker", broker)
    return timeline, built


def _run_lifespan(monkeypatch, *, consumer_type=Recorder) -> tuple[list, dict[str, Recorder]]:
    timeline, built = _installed(monkeypatch, consumer_type)

    async def scenario() -> None:
        events = runtime.start_events_runtime(_settings(), session_factory=object())
        await events.stop()

    asyncio.run(scenario())
    return timeline, built


def test_the_runtime_consumes_account_events_in_the_service_own_group(monkeypatch) -> None:
    _, built = _run_lifespan(monkeypatch)

    consumer = built["consumer"]
    assert consumer.kwargs["topic"] == ACCOUNT_EVENTS_TOPIC
    assert consumer.kwargs["group_id"] == ACCOUNT_EVENTS_CONSUMER_GROUP
    assert consumer.kwargs["bootstrap_servers"] == "127.0.0.1:29092"
    assert isinstance(consumer.kwargs["handler"].__self__, AccountLifecycleHandler)
    assert consumer.kwargs["tracing"] is None  # none was given: no span is made of a delivery
    assert consumer.kwargs["instrumentation"] is None  # and nothing is told of a send or a delivery
    assert built["broker"].kwargs["tracing"] is None  # none was given: no span is made of a publish
    assert built["broker"].kwargs["instrumentation"] is None


def test_the_consumer_keeps_what_it_gives_up_on_and_retries_as_the_settings_say(monkeypatch) -> None:
    _, built = _run_lifespan(monkeypatch)

    consumer = built["consumer"]

    assert consumer.kwargs["handler_name"] == AccountLifecycleHandler.handler_name
    assert type(consumer.kwargs["dead_letters"]) is SqlAlchemyDeadLetterStore
    assert (consumer.kwargs["max_attempts"], consumer.kwargs["retry_backoff_seconds"]) == (6, 1.0)


def test_the_broker_and_the_consumer_are_given_the_application_s_tracing(monkeypatch) -> None:
    """Each event the broker publishes is a span under the span that was open when the event was
    recorded, and each message the consumer delivers is one in the trace the record came in."""
    tracing = Kept().tracing
    _, built = _installed(monkeypatch)

    async def scenario() -> None:
        await runtime.start_events_runtime(_settings(), object(), tracing=tracing).stop()

    asyncio.run(scenario())

    assert built["broker"].kwargs["tracing"] is tracing
    assert built["consumer"].kwargs["tracing"] is tracing


def test_the_broker_and_the_consumer_are_given_the_application_s_instrumentation(
    monkeypatch,
) -> None:
    """What the broker answered of each event published, and how each delivery ended, is told to it."""
    instrumentation = Instrumentation()
    _, built = _installed(monkeypatch)

    async def scenario() -> None:
        events = runtime.start_events_runtime(
            _settings(), object(), instrumentation=instrumentation
        )
        await events.stop()

    asyncio.run(scenario())

    assert built["broker"].kwargs["instrumentation"] is instrumentation
    assert built["consumer"].kwargs["instrumentation"] is instrumentation


def test_it_publishes_the_outbox_on_the_ledger_topic_through_the_broker(monkeypatch) -> None:
    published = {}

    class Publisher:
        def __init__(self, *, outbox, broker, topic) -> None:
            published.update(outbox=outbox, broker=broker, topic=topic)

        async def run_forever(self, interval_seconds: float) -> None:
            await asyncio.sleep(3600)

    monkeypatch.setattr(runtime, "OutboxPublisher", Publisher)
    session_factory = object()
    _, built = _installed(monkeypatch)

    async def scenario() -> None:
        events = runtime.start_events_runtime(_settings(), session_factory=session_factory)
        await events.stop()

    asyncio.run(scenario())

    assert published["topic"] == LEDGER_EVENTS_TOPIC
    assert published["broker"] is built["broker"]
    assert type(published["outbox"]) is SqlAlchemyEventOutbox


def test_the_runtime_answers_the_consumer_lag_for_the_metrics(monkeypatch) -> None:
    timeline, built = _installed(monkeypatch, consumer_type=MeasuringConsumer)

    async def scenario() -> None:
        events = runtime.start_events_runtime(_settings(), session_factory=object())
        lag = events.lag
        await events.stop()
        return lag

    lag = asyncio.run(scenario())

    assert lag.messages == 150
    assert lag == built["consumer"].lag  # the consumer's own measurement, as it made it
    # The real thread is given the one way there is to measure it.
    assert built["consumer"].kwargs["measure_lag"] is behind_the_end


def test_stopping_ends_the_publisher_first_then_the_consumer_then_the_broker(monkeypatch) -> None:
    """Both workers open units of work: both must be down before the engine goes."""
    timeline, _ = _run_lifespan(monkeypatch)

    assert timeline == [
        "consumer started",
        "consumer stop requested (publisher stopped)",
        "consumer joined after at most 10s",
        "broker closed",
    ]


def test_a_consumer_that_will_not_stop_is_reported_and_left_to_end_with_the_process(
    monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    timeline, _ = _run_lifespan(monkeypatch, consumer_type=StillRunningConsumer)

    assert timeline[-2:] == ["consumer joined after at most 10s", "broker closed"]
    (left,) = caplog.records
    assert left.getMessage() == (
        "the events consumer did not stop in time; it is a daemon thread and ends with the process"
    )
    assert (left.levelno, left.waited_ms) == (logging.ERROR, 10_000)
