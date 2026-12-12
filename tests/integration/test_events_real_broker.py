"""The Kafka adapters against a real broker.

Skipped, with a clear reason, when no Kafka is reachable at
``KAFKA_BOOTSTRAP_SERVERS`` (CI has no broker). Nothing here touches the
platform's real topics or consumer groups: each test gets a topic of its
own and groups of its own (``tests.support.kafka``).
"""

import json
import logging
import threading
import time
from uuid import UUID, uuid4

import pytest
from kafka import KafkaProducer
from sqlalchemy import text

from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.events.envelope import parse_event
from app.application.ledger.events.outbox_publisher import OutboxPublisher
from app.infrastructure.db.engine import create_db_engine, create_session_factory
from app.infrastructure.db.repositories.dead_letter_event import SqlAlchemyDeadLetterStore
from app.infrastructure.db.repositories.outbox_event import SqlAlchemyEventOutbox
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.infrastructure.events.broker import KafkaEventBroker
from app.infrastructure.events.consumer import EventConsumerThread, behind_the_end
from tests.support.database import count
from tests.support.events import (
    A_CALLERS_SPAN,
    A_TRACE,
    A_TRACE_PARENT,
    ALICES_NUMBER,
    CAROLS_NUMBER,
    account_opened,
    at,
)
from tests.support.kafka import bootstrap_servers, broker_is_reachable, own_group, own_topic
from tests.support.schema import read_row
from tests.support.tracing import (
    CLIENT,
    CONSUMER,
    PRODUCER,
    Kept,
    assert_beside_the_standard,
    the_span,
)
from tests.support.versions import opening_v2

_WAIT_SECONDS = 30.0
#: More than one poll's worth, so the lag is seen going down before it is gone.
_BACKLOG = 150


@pytest.fixture(scope="module")
def kafka() -> str:
    bootstrap = bootstrap_servers()
    if not broker_is_reachable(bootstrap):
        pytest.skip(f"no Kafka broker reachable at {bootstrap}", allow_module_level=True)
    return bootstrap


def _publish(broker: str, topic: str, key: str, envelope: dict) -> None:
    KafkaEventBroker(broker).publish(topic, key, envelope)


def _consume_until(
    bootstrap: str,
    topic: str,
    handler,
    done: threading.Event,
    group: str,
    session_factory,
    *,
    tracing=None,
) -> None:
    """Run a consumer group until ``done`` is set; stop it either way."""
    consumer = EventConsumerThread(
        bootstrap_servers=bootstrap,
        group_id=group,
        topic=topic,
        handler=handler,
        handler_name=AccountLifecycleHandler.handler_name,
        dead_letters=SqlAlchemyDeadLetterStore(session_factory),
        tracing=tracing,
    )
    consumer.start()
    try:
        assert done.wait(_WAIT_SECONDS), f"nothing reached the consumer on {topic} within {_WAIT_SECONDS}s"
    finally:
        consumer.stop()
        consumer.join(timeout=10)


def _account_status(engine, number: str) -> str:
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT status FROM ledger_accounts WHERE reference = :reference"),
            {"reference": number},
        ).scalar_one()


class TestConsumingAccountEvents:
    def test_an_opening_reaches_the_ledger_through_the_consumer_thread(
        self, kafka, session_factory, engine
    ) -> None:
        with own_topic(kafka) as topic:
            bank_account = uuid4()
            _publish(
                kafka,
                topic,
                str(bank_account),
                account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)),
            )
            ledger = AccountLifecycleHandler(lambda: SqlAlchemyUnitOfWork(session_factory))
            done = threading.Event()

            def handler(envelope: dict) -> None:
                ledger.handle(envelope)
                done.set()

            _consume_until(
                kafka, topic, handler, done, own_group("ledger-it-account-events"), session_factory
            )

            assert _account_status(engine, ALICES_NUMBER) == "PENDING_ACTIVATION"
            assert count(engine, "outbox_events") == 1  # the provisioning was announced

    def test_a_redelivered_opening_provisions_once(self, kafka, session_factory, engine) -> None:
        """The same event twice on the topic — the ledger's inbox keeps it to one."""
        with own_topic(kafka) as topic:
            bank_account = uuid4()
            message = account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0))
            for _ in range(2):
                _publish(kafka, topic, str(bank_account), message)
            ledger = AccountLifecycleHandler(lambda: SqlAlchemyUnitOfWork(session_factory))
            handled, done = [], threading.Event()

            def handler(envelope: dict) -> None:
                ledger.handle(envelope)
                handled.append(envelope["event_id"])
                if len(handled) == 2:
                    done.set()

            _consume_until(
                kafka, topic, handler, done, own_group("ledger-it-account-events"), session_factory
            )

            assert len(handled) == 2
            assert count(engine, "ledger_accounts") == 1
            assert count(engine, "outbox_events") == 1
            assert count(engine, "processed_events") == 1  # one event id, remembered once

    def test_a_message_the_ledger_cannot_process_is_dead_lettered_and_does_not_block_the_next(
        self, kafka, session_factory, engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An opening in a version the ledger does not speak: kept whole in the ledger's
        own store, with why — and the events behind it on the topic are applied."""
        with own_topic(kafka) as topic:
            newer = opening_v2(uuid4(), ALICES_NUMBER, occurred_at=at(0))
            _publish(kafka, topic, newer["aggregate_id"], newer)
            good = account_opened(uuid4(), CAROLS_NUMBER, occurred_at=at(0))
            _publish(kafka, topic, good["aggregate_id"], good)
            ledger = AccountLifecycleHandler(lambda: SqlAlchemyUnitOfWork(session_factory))
            done = threading.Event()

            def handler(envelope: dict) -> None:
                ledger.handle(envelope)
                done.set()

            with caplog.at_level(logging.ERROR, logger="app.infrastructure.events.delivery"):
                _consume_until(
                    kafka, topic, handler, done, own_group("ledger-it-dead-letter"), session_factory
                )

            assert [
                record.getMessage() for record in caplog.records
            ] == ["a message is kept as a dead letter until it is replayed"]
            assert count(engine, "dead_letter_events") == 1
            assert read_row(
                engine,
                "SELECT event_id, failure, topic_offset FROM dead_letter_events",
                {},
            ) == (UUID(newer["event_id"]), "UNPROCESSABLE", 0)
            assert _account_status(engine, CAROLS_NUMBER) == "PENDING_ACTIVATION"
            assert count(engine, "ledger_accounts") == 1  # nothing of the newer opening was applied

    def test_a_record_is_handled_in_the_trace_its_header_names(
        self, kafka, session_factory, engine, settings
    ) -> None:
        """What the broker carries: the header a record is published with is the one the
        delivery reads — and the handling's statements run under the message's span."""
        with own_topic(kafka) as topic:
            kept = Kept()
            # An engine of this test's own, watched by its tracing: the suite's is
            # shared by every test of the session.
            watched = create_db_engine(settings)
            kept.tracing.watch_database(watched)
            in_the_trace = create_session_factory(watched)
            opened = account_opened(uuid4(), ALICES_NUMBER, occurred_at=at(0))
            try:
                KafkaEventBroker(kafka).publish(
                    topic, opened["aggregate_id"], opened, trace_parent=A_TRACE_PARENT
                )
                ledger = AccountLifecycleHandler(lambda: SqlAlchemyUnitOfWork(in_the_trace))
                done = threading.Event()

                def handler(envelope: dict) -> None:
                    ledger.handle(envelope)
                    done.set()

                _consume_until(
                    kafka,
                    topic,
                    handler,
                    done,
                    own_group("ledger-it-in-a-trace"),
                    in_the_trace,
                    tracing=kept.tracing,
                )
            finally:
                watched.dispose()

            message = the_span(kept.spans, f"process {topic}")
            statements = [span for span in kept.spans if span["kind"] == CLIENT]
            assert (message["kind"], message["trace_id"], message["parent_span_id"]) == (
                CONSUMER,
                A_TRACE,
                A_CALLERS_SPAN,
            )
            # The message's span and the handling's statements, nothing else: each statement
            # under it, in the trace the record came in, and named by its verb alone.
            assert {"INSERT", "SELECT"} <= {span["name"] for span in statements}
            assert len(kept.spans) == len(statements) + 1
            assert {(span["trace_id"], span["parent_span_id"]) for span in statements} == {
                (A_TRACE, message["span_id"])
            }
            assert_beside_the_standard(kept.spans)
            assert _account_status(engine, ALICES_NUMBER) == "PENDING_ACTIVATION"

    def test_a_record_is_published_and_processed_in_one_trace_through_the_broker(
        self, kafka, session_factory, engine, settings
    ) -> None:
        """What the broker carries, end to end: sending a record is a span under the span its
        event kept, the record carries that span's context, and the handling of it is under the
        sending — one trace from the request that recorded the event on."""
        with own_topic(kafka) as topic:
            kept = Kept()
            # An engine of this test's own, watched by its tracing: the suite's is
            # shared by every test of the session.
            watched = create_db_engine(settings)
            kept.tracing.watch_database(watched)
            in_the_trace = create_session_factory(watched)
            opened = account_opened(uuid4(), ALICES_NUMBER, occurred_at=at(0))
            try:
                KafkaEventBroker(kafka, tracing=kept.tracing).publish(
                    topic, opened["aggregate_id"], opened, trace_parent=A_TRACE_PARENT
                )
                ledger = AccountLifecycleHandler(lambda: SqlAlchemyUnitOfWork(in_the_trace))
                done = threading.Event()

                def handler(envelope: dict) -> None:
                    ledger.handle(envelope)
                    done.set()

                _consume_until(
                    kafka,
                    topic,
                    handler,
                    done,
                    own_group("ledger-it-published-in-a-trace"),
                    in_the_trace,
                    tracing=kept.tracing,
                )
            finally:
                watched.dispose()

            published = the_span(kept.spans, f"publish {topic}")
            message = the_span(kept.spans, f"process {topic}")
            statements = [span for span in kept.spans if span["kind"] == CLIENT]
            assert (published["kind"], published["trace_id"], published["parent_span_id"]) == (
                PRODUCER,
                A_TRACE,
                A_CALLERS_SPAN,
            )
            assert (message["trace_id"], message["parent_span_id"]) == (
                A_TRACE,
                published["span_id"],
            )
            # The publishing, the message's span and the handling's statements: nothing else.
            assert len(kept.spans) == len(statements) + 2
            assert {(span["trace_id"], span["parent_span_id"]) for span in statements} == {
                (A_TRACE, message["span_id"])
            }
            assert_beside_the_standard(kept.spans)
            assert _account_status(engine, ALICES_NUMBER) == "PENDING_ACTIVATION"

    def test_the_consumer_measures_how_far_behind_its_topic_it_is(
        self, kafka, session_factory
    ) -> None:
        """The broker's own numbers: what the group has not committed past."""
        with own_topic(kafka) as topic:
            producer = KafkaProducer(bootstrap_servers=kafka, acks="all")
            for number in range(_BACKLOG):
                producer.send(
                    topic, key=str(number).encode(), value=json.dumps({"n": number}).encode()
                ).get(timeout=10)
            producer.close()
            handled, done, measured = [], threading.Event(), []

            def handler(envelope: dict) -> None:
                handled.append(envelope["n"])
                if len(handled) == _BACKLOG:
                    done.set()

            def measure(consumer) -> int | None:
                behind = behind_the_end(consumer)
                if behind is not None:
                    measured.append(behind)
                return behind

            consumer = EventConsumerThread(
                bootstrap_servers=kafka,
                group_id=own_group("ledger-it-lag"),
                topic=topic,
                handler=handler,
                handler_name=AccountLifecycleHandler.handler_name,
                dead_letters=SqlAlchemyDeadLetterStore(session_factory),
                lag_sample_seconds=0,  # after every poll
                measure_lag=measure,
            )
            consumer.start()
            try:
                assert done.wait(_WAIT_SECONDS), "the backlog was not consumed"
                assert measured[0] == _BACKLOG  # seen before the first of it was handled
                assert measured == sorted(measured, reverse=True)  # and it only ever went down
                deadline = time.monotonic() + _WAIT_SECONDS
                while consumer.lag is None or consumer.lag.messages:
                    assert time.monotonic() < deadline, f"lag never reached zero: {measured[-3:]}"
                    time.sleep(0.05)
            finally:
                consumer.stop()
                consumer.join(timeout=10)


class TestPublishingTheLedgerEvents:
    def test_what_the_outbox_publishes_is_read_as_the_same_event(
        self, kafka, session_factory, engine
    ) -> None:
        with own_topic(kafka) as topic:
            aggregate = uuid4()
            with SqlAlchemyUnitOfWork(session_factory) as uow:
                uow.events.record("ledger.account.provisioned", aggregate, {"account_number": ALICES_NUMBER})
                uow.commit()
            outbox = SqlAlchemyEventOutbox(session_factory)
            (written,) = outbox.fetch_unpublished(10)
            publisher = OutboxPublisher(outbox=outbox, broker=KafkaEventBroker(kafka), topic=topic)

            assert publisher.publish_pending() == 1

            assert outbox.fetch_unpublished(10) == []  # stamped once the broker took it
            received, done = [], threading.Event()

            def handler(envelope: dict) -> None:
                received.append(envelope)
                done.set()

            _consume_until(
                kafka, topic, handler, done, own_group("ledger-it-readers"), session_factory
            )
            (envelope,) = received
            event = parse_event(envelope)
            assert (event.event_id, event.event_type, event.aggregate_id) == (
                written.event_id,
                "ledger.account.provisioned",
                aggregate,
            )
            assert (event.producer, dict(event.payload)) == (
                "ledger-service",
                {"account_number": ALICES_NUMBER},
            )
            assert publisher.publish_pending() == 0  # nothing is published twice
