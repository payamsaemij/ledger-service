"""The envelopes on the wire, as contracts (CONTRACT-C).

Two topics, two producers, one shape: the platform's envelope. What Account
Service publishes is described in ``tests/support/contracts`` and checked
here against the events the ledger is driven with, and against what the
ledger itself refuses; what the ledger publishes is checked against the
same description in ``tests/api/test_contract_api.py``, on the events it
really wrote. A change on either side fails a test on the day it is made.
"""

import json
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.exceptions import MalformedEventError
from tests.support.contracts import HERE, SCHEMAS
from tests.support.contracts.envelopes import ACCOUNT_EVENTS, described
from tests.support.events import ALICES_NUMBER, account_opened, account_status_changed, at
from tests.unit.application.fakes import InMemoryStore, InMemoryUnitOfWork

ENVELOPE_FIELDS = (
    "event_id",
    "event_type",
    "aggregate_id",
    "occurred_at",
    "producer",
    "schema_version",
    "payload",
)


def _an_opening() -> dict:
    return account_opened(uuid4(), ALICES_NUMBER, occurred_at=at(0))


def test_the_schemas_on_disk_say_what_the_models_say() -> None:
    """They are written by ``python -m tests.support.contracts``: a model changed
    without being written again is caught here."""
    for name, envelope in SCHEMAS.items():
        assert json.loads((HERE / name).read_text(encoding="utf-8")) == described(envelope), name


def test_what_account_service_publishes_is_what_the_schema_describes() -> None:
    opened = ACCOUNT_EVENTS.validate_python(_an_opening())
    frozen = ACCOUNT_EVENTS.validate_python(
        account_status_changed(uuid4(), "FROZEN", previous_status="ACTIVE", occurred_at=at(1))
    )

    assert (opened.event_type, opened.payload.account_number) == ("account.opened", ALICES_NUMBER)
    assert (frozen.event_type, frozen.payload.previous_status, frozen.payload.new_status) == (
        "account.status.changed",
        "ACTIVE",
        "FROZEN",
    )


def test_why_and_by_whom_travel_when_they_are_known() -> None:
    explained = account_status_changed(
        uuid4(), "BLOCKED", previous_status="ACTIVE", occurred_at=at(1)
    )
    explained["payload"].update(reason="suspected fraud", actor=str(uuid4()))

    payload = ACCOUNT_EVENTS.validate_python(explained).payload

    assert (payload.reason, payload.actor) == (
        "suspected fraud",
        UUID(explained["payload"]["actor"]),
    )


@pytest.mark.parametrize("field", ENVELOPE_FIELDS)
def test_a_message_without_a_field_the_schema_requires_is_refused_by_the_ledger(field: str) -> None:
    """What the schema says is required is what the ledger will not act without."""
    message = _an_opening()
    del message[field]

    with pytest.raises(ValidationError):
        ACCOUNT_EVENTS.validate_python(message)
    with pytest.raises(MalformedEventError):
        AccountLifecycleHandler(lambda: InMemoryUnitOfWork(InMemoryStore())).handle(message)


def test_a_field_outside_the_contract_is_a_change_of_contract() -> None:
    """A consumer may be strict, so a new field is added on purpose — by changing the
    contract — not by sending it."""
    message = _an_opening()
    message["trace_id"] = "abc123"

    with pytest.raises(ValidationError, match="trace_id"):
        ACCOUNT_EVENTS.validate_python(message)
