"""The service's published contracts, replayed against the real application.

A contract is what another service is written against, so it is written
down (``tests/support/contracts``): the API document; the requests Transfer
Service and Lending Service send, with the answers the ledger gave them; and
the envelopes of the events the ledger announces. Every file is replayed
here against the real service, so the service fails a test on the day it
stops saying what it published.
"""

import json
import re
from uuid import uuid4

import pytest

from app.application.ledger.commands.post_journal import PostJournalHandler
from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.events.ledger_events import envelope_of
from app.domain.ledger import AccountReference
from app.infrastructure.db.repositories.outbox_event import SqlAlchemyEventOutbox
from tests.api.conftest import SUITE_SETTINGS
from tests.support.api import ACCOUNTS, AUTH, as_service
from tests.support.contracts import OPENAPI, a_world_from, operation_examples, served_openapi
from tests.support.contracts.envelopes import LEDGER_EVENTS
from tests.support.events import (
    ALICES_NUMBER,
    CAROLS_NUMBER,
    account_opened,
    account_status_changed,
    at,
)
from tests.support.world import fund

ANNOUNCED = [
    "ledger.account.closing",
    "ledger.account.provisioned",
    "ledger.account.provisioned",
    "ledger.account.provisioning_failed",
]


def _published(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _balance(client, number: str) -> int:
    return client.get(f"{ACCOUNTS}/{number}/balance", headers=AUTH).json()["balance"]


class TestTheApiDocument:
    def test_the_document_served_is_the_document_published(self) -> None:
        served = json.dumps(served_openapi(SUITE_SETTINGS), indent=2, ensure_ascii=False) + "\n"

        assert served == OPENAPI.read_text(encoding="utf-8")

    def test_the_application_the_tests_run_is_the_one_documented(self, client) -> None:
        """The snapshot is not of some other application: this one answers with it.
        Only ``info`` may differ — a deployment names the service as it likes."""
        served = client.get("/openapi.json").json()
        expected = served_openapi(SUITE_SETTINGS)
        served.pop("info")
        expected.pop("info")

        assert served == expected


def test_every_request_in_the_examples_is_one_the_document_describes() -> None:
    paths = json.loads(OPENAPI.read_text(encoding="utf-8"))["paths"]

    for example in operation_examples():
        for step in _published(example)["requests"]:
            request = step["request"]
            described_by = [
                path
                for path in paths
                if re.fullmatch(re.sub(r"\{[^/]+\}", r"[^/]+", path), request["path"])
            ]

            assert described_by, (example.name, request["path"])
            assert request["method"].lower() in paths[described_by[0]], (example.name, request)


@pytest.mark.parametrize("example", operation_examples(), ids=lambda path: path.stem)
def test_the_ledger_answers_a_published_example_as_it_published(
    client, uow_factory, example
) -> None:
    """Given the accounts the example starts from, every request in it — sent
    by the service that sends it — is answered as published, and the balances
    end where the example says."""
    published = _published(example)
    a_world_from(published["given"], uow_factory)

    for step in published["requests"]:
        request = step["request"]
        response = client.request(
            request["method"],
            request["path"],
            json=request.get("body"),
            headers=as_service(published["as"]),
        )

        assert response.status_code == step["status"], response.text
        expected = dict(step["response"])
        if expected.get("journal_entry_id") is not None:
            # A journal entry's id is minted as the entry is posted: whatever
            # the ledger minted here stands for the example's.
            expected["journal_entry_id"] = response.json()["journal_entry_id"]
        assert response.json() == expected

    for number, rials in published["then"].items():
        assert _balance(client, number) == rials, number


def test_every_event_the_ledger_announces_is_one_it_published(uow_factory, session_factory) -> None:
    """Each of the ledger's three events, taken from the outbox the real handler
    wrote and wrapped as the publisher wraps it."""
    handler = AccountLifecycleHandler(uow_factory)
    carol = uuid4()
    handler.handle(account_opened(uuid4(), ALICES_NUMBER, occurred_at=at(0)))
    handler.handle(account_opened(uuid4(), "not an account number", occurred_at=at(1)))
    handler.handle(account_opened(carol, CAROLS_NUMBER, occurred_at=at(2)))
    handler.handle(
        account_status_changed(
            carol, "ACTIVE", previous_status="PENDING_ACTIVATION", occurred_at=at(3)
        )
    )
    fund(lambda: PostJournalHandler(uow_factory()), {AccountReference(CAROLS_NUMBER): 50})
    handler.handle(
        account_status_changed(carol, "CLOSED", previous_status="ACTIVE", occurred_at=at(4))
    )

    rows = SqlAlchemyEventOutbox(session_factory).fetch_unpublished(100)
    announced = [LEDGER_EVENTS.validate_python(envelope_of(row)) for row in rows]

    assert sorted(event.event_type for event in announced) == ANNOUNCED
