"""The Kafka adapters against a real broker.

Skipped, with a clear reason, when no Kafka is reachable at
``KAFKA_BOOTSTRAP_SERVERS`` (CI has no broker). Nothing here touches the
platform's real topics or consumer groups: each test gets a topic of its
own and groups of its own (``tests.support.kafka``).
"""

import logging
import threading
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.events.envelope import parse_event
from app.application.ledger.events.outbox_publisher import OutboxPublisher
from app.infrastructure.db.repositories.dead_letter_event import SqlAlchemyDeadLetterStore
from app.infrastructure.db.repositories.outbox_event import SqlAlchemyEventOutbox
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.infrastructure.events.broker import KafkaEventBroker
from app.infrastructure.events.consumer import EventConsumerThread
from tests.support.database import count
from tests.support.events import (
    ALICES_NUMBER,
    CAROLS_NUMBER,
    account_opened,
    at,
)
from tests.support.kafka import bootstrap_servers, broker_is_reachable, own_group, own_topic
from tests.support.schema import read_row
from tests.support.versions import opening_v2

_WAIT_SECONDS = 30.0


@pytest.fixture(scope="module")
def kafka() -> str:
    bootstrap = bootstrap_servers()
    if not broker_is_reachable(bootstrap):
        pytest.skip(f"no Kafka broker reachable at {bootstrap}", allow_module_level=True)
    return bootstrap


def _publish(broker: str, topic: str, key: str, envelope: dict) -> None:
    KafkaEventBroker(broker).publish(topic, key, envelope)


def _consume_until(
    bootstrap: str, topic: str, handler, done: threading.Event, group: str, session_factory
) -> None:
    """Run a consumer group until ``done`` is set; stop it either way."""
    consumer = EventConsumerThread(
        bootstrap_servers=bootstrap,
        group_id=group,
        topic=topic,
        handler=handler,
        handler_name=AccountLifecycleHandler.handler_name,
        dead_letters=SqlAlchemyDeadLetterStore(session_factory),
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

            assert "dead-lettered message" in caplog.text
            assert count(engine, "dead_letter_events") == 1
            assert read_row(
                engine,
                "SELECT event_id, failure, topic_offset FROM dead_letter_events",
                {},
            ) == (UUID(newer["event_id"]), "UNPROCESSABLE", 0)
            assert _account_status(engine, CAROLS_NUMBER) == "PENDING_ACTIVATION"
            assert count(engine, "ledger_accounts") == 1  # nothing of the newer opening was applied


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
