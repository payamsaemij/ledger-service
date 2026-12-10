"""The event-delivery API through the real application.

Dead letters and abandoned events are kept by the service (Issue 14); these
endpoints are how an operator sees them one message at a time and sends
them back. Every test goes through the real application against the scratch
database, with the real handler, the real stores and the real publisher's
own way back.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.events.ports import Failure
from app.infrastructure.db.repositories.dead_letter_event import SqlAlchemyDeadLetterStore
from app.infrastructure.db.repositories.outbox_event import SqlAlchemyEventOutbox
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.infrastructure.events.delivery import EventDelivery
from tests.support.api import ACCOUNTS, AUTH, EVENTS
from tests.support.events import (
    ALICES_NUMBER,
    CAROLS_NUMBER,
    account_opened,
    at,
    given_up_on,
    on_the_wire,
)
from tests.support.versions import opening_v2
from tests.support.world import open_world

#: A number no test world opens.
DAVES_NUMBER = "903019700101123451"
DEAD_LETTERS = f"{EVENTS}/dead-letters"
ABANDONED = f"{EVENTS}/abandoned"


def _give_up_on(session_factory, message, offset: int = 0) -> None:
    """What the consumer does with a message it cannot handle: keeps it, and moves on."""
    EventDelivery(
        AccountLifecycleHandler(lambda: SqlAlchemyUnitOfWork(session_factory)).handle,
        handler_name=AccountLifecycleHandler.handler_name,
        dead_letters=SqlAlchemyDeadLetterStore(session_factory),
        max_attempts=1,
        backoff_seconds=0,
        pause=lambda seconds: False,
    ).deliver(
        _Consumer(),
        _message(on_the_wire(message) if isinstance(message, dict) else message, offset),
    )


class _Consumer:
    def commit(self) -> None: ...

    def seek(self, partition, offset: int) -> None: ...


def _message(value: bytes, offset: int) -> SimpleNamespace:
    return SimpleNamespace(
        topic="account.events.v1",
        partition=0,
        offset=offset,
        key=None,
        value=value,
        headers=[],
    )


def _kept_while_the_database_was_down(session_factory, message: dict) -> None:
    """An event the ledger applies as it stands; its handling failed for a passing reason."""
    SqlAlchemyDeadLetterStore(session_factory).record(
        given_up_on(
            message, failure=Failure.RETRIES_EXHAUSTED, reason="the database was down", attempts=6
        )
    )


def _waiting(client) -> list[dict]:
    response = client.get(DEAD_LETTERS, headers=AUTH)
    assert response.status_code == 200
    return response.json()


class TestAuthentication:
    @pytest.mark.parametrize(
        "call",
        [
            lambda c: c.get(DEAD_LETTERS),
            lambda c: c.post(f"{DEAD_LETTERS}/replay"),
            lambda c: c.get(ABANDONED),
            lambda c: c.post(f"{ABANDONED}/requeue"),
        ],
        ids=[
            "listing dead letters",
            "replaying them",
            "listing abandoned events",
            "re-queueing them",
        ],
    )
    def test_it_refuses_a_call_without_the_token(self, client, uow_factory, call) -> None:
        open_world(uow_factory)

        response = call(client)

        assert response.status_code == 401
        assert response.json() == {"detail": "invalid or missing service token"}


class TestDeadLetters:
    def test_what_waits_is_listed_oldest_first_with_why(
        self, client, uow_factory, session_factory
    ) -> None:
        open_world(uow_factory)
        newer = opening_v2(uuid4(), ALICES_NUMBER, occurred_at=at(0))
        _give_up_on(session_factory, newer, offset=4)
        _give_up_on(session_factory, b"not json at all", offset=5)

        listed = _waiting(client)

        assert [
            (d["event_type"], d["schema_version"], d["failure"], d["offset"]) for d in listed
        ] == [
            ("account.opened", 2, "UNPROCESSABLE", 4),
            (None, None, "UNPROCESSABLE", 5),
        ]
        first = listed[0]
        assert first["event_id"] == newer["event_id"]
        assert "is not a version the ledger speaks" in first["reason"]
        assert (first["attempts"], first["handler_name"], first["topic"], first["partition"]) == (
            1,
            "ledger.account-lifecycle",
            "account.events.v1",
            0,
        )
        assert first["value"] == on_the_wire(newer).decode("utf-8")
        assert (first["replay_attempts"], first["last_error"]) == (0, None)
        assert first["failed_at"].endswith("Z")

    def test_a_replay_that_changes_nothing_says_so_and_leaves_why_beside_each(
        self, client, uow_factory, session_factory
    ) -> None:
        open_world(uow_factory)
        _give_up_on(
            session_factory, opening_v2(uuid4(), ALICES_NUMBER, occurred_at=at(0)), offset=4
        )
        _give_up_on(session_factory, b"not json at all", offset=5)

        response = client.post(f"{DEAD_LETTERS}/replay", headers=AUTH)

        assert response.status_code == 200
        assert response.json() == {"replayed": 0, "still_waiting": 2}
        again = _waiting(client)
        assert [d["replay_attempts"] for d in again] == [1, 1]
        assert "is not a version the ledger speaks" in again[0]["last_error"]
        assert again[1]["last_error"].startswith("JSONDecodeError:")

    def test_a_replay_applies_what_the_ledger_can_apply_and_the_rest_goes_on_waiting(
        self, client, uow_factory, session_factory
    ) -> None:
        open_world(uow_factory)
        _kept_while_the_database_was_down(
            session_factory, account_opened(uuid4(), CAROLS_NUMBER, occurred_at=at(0))
        )
        _give_up_on(session_factory, opening_v2(uuid4(), DAVES_NUMBER, occurred_at=at(0)), offset=4)

        response = client.post(f"{DEAD_LETTERS}/replay", headers=AUTH)

        assert response.status_code == 200
        assert response.json() == {"replayed": 1, "still_waiting": 1}
        assert (
            client.get(f"{ACCOUNTS}/{CAROLS_NUMBER}", headers=AUTH).status_code == 200
        )  # Carol's account now
        assert (
            client.get(f"{ACCOUNTS}/{DAVES_NUMBER}", headers=AUTH).status_code == 404
        )  # never opened: version 2
        assert [d["schema_version"] for d in _waiting(client)] == [2]

    def test_the_list_is_bounded(self, client, uow_factory, session_factory) -> None:
        open_world(uow_factory)
        for offset in (3, 4, 5):
            _give_up_on(session_factory, b"not json at all", offset=offset)

        assert len(client.get(DEAD_LETTERS, headers=AUTH).json()) == 3
        assert len(client.get(f"{DEAD_LETTERS}?limit=2", headers=AUTH).json()) == 2
        assert client.get(f"{DEAD_LETTERS}?limit=0", headers=AUTH).status_code == 422
        assert client.get(f"{DEAD_LETTERS}?limit=201", headers=AUTH).status_code == 422


class TestAbandonedEvents:
    def _two_abandoned(self, uow_factory, session_factory) -> list:
        with uow_factory() as uow:
            for _ in range(2):
                uow.events.record("ledger.account.closing", uuid4(), {"balance": 100})
            uow.commit()
        outbox = SqlAlchemyEventOutbox(session_factory)
        abandoned = outbox.fetch_unpublished(10)
        for event in abandoned:
            outbox.abandon(event.event_id, "the broker refused the record")
        return abandoned

    def test_what_was_set_aside_is_listed_with_why(
        self, client, uow_factory, session_factory
    ) -> None:
        open_world(uow_factory)
        abandoned = self._two_abandoned(uow_factory, session_factory)

        response = client.get(ABANDONED, headers=AUTH)

        assert response.status_code == 200
        listed = response.json()
        assert [event["event_id"] for event in listed] == [
            str(event.event_id) for event in abandoned
        ]
        assert listed[0] == {
            "event_id": str(abandoned[0].event_id),
            "event_type": "ledger.account.closing",
            "aggregate_id": str(abandoned[0].aggregate_id),
            "payload": {"balance": 100},
            "created_at": listed[0]["created_at"],
            "publish_attempts": 1,
            "abandoned_at": listed[0]["abandoned_at"],
            "last_error": "the broker refused the record",
        }
        assert listed[0]["abandoned_at"].endswith("Z")

    def test_requeueing_puts_them_back_to_waiting_for_the_publisher(
        self, client, uow_factory, session_factory
    ) -> None:
        open_world(uow_factory)
        abandoned = self._two_abandoned(uow_factory, session_factory)
        outbox = SqlAlchemyEventOutbox(session_factory)

        response = client.post(f"{ABANDONED}/requeue", headers=AUTH)

        assert response.status_code == 200
        assert response.json() == {"requeued": 2}
        assert client.get(ABANDONED, headers=AUTH).json() == []
        assert [event.event_id for event in outbox.fetch_unpublished(10)] == [
            event.event_id for event in abandoned
        ]  # in the order they were written: they go out on the publisher's next cycle

    def test_requeueing_with_nothing_abandoned_requeues_nothing(self, client, uow_factory) -> None:
        open_world(uow_factory)

        response = client.post(f"{ABANDONED}/requeue", headers=AUTH)

        assert (response.status_code, response.json()) == (200, {"requeued": 0})


class TestTheDocumentedContract:
    def test_the_api_document_describes_event_delivery(self, client) -> None:
        document = client.get("/openapi.json").json()

        for path, method in (
            (DEAD_LETTERS, "get"),
            (f"{DEAD_LETTERS}/replay", "post"),
            (ABANDONED, "get"),
            (f"{ABANDONED}/requeue", "post"),
        ):
            assert document["paths"][path][method]["tags"] == ["events"]
        dead_letter = document["components"]["schemas"]["DeadLetterRead"]["properties"]
        assert {"event_id", "failure", "reason", "value", "replay_attempts", "last_error"} <= set(
            dead_letter
        )
