"""Events as they arrive from Account Service, built the way that service builds them.

The envelope is the platform's contract (CONTRACT-C): see
``app/application/ledger/events/envelope.py``.
"""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.application.ledger.events.account_events import HANDLER_NAME
from app.application.ledger.events.envelope import EventIdentity, identify
from app.application.ledger.events.ports import DeadLetter, Failure

#: The topic Account Service announces its accounts on.
ACCOUNT_EVENTS_TOPIC = "account.events.v1"
ACCOUNT_SERVICE = "account-service"

ACCOUNT_OPENED = "account.opened"
ACCOUNT_STATUS_CHANGED = "account.status.changed"

#: A context as W3C Trace Context writes it — the ``traceparent`` that a call
#: or a record carries when the one that sent it had a span open. The trace's
#: id and the sender's span, as the tests read them of it.
A_TRACE_PARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
A_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
A_CALLERS_SPAN = "00f067aa0ba902b7"

#: An 18-digit number in Account Service's format (``90`` + type + serial + check digit).
ALICES_NUMBER = "901019700101123456"
CAROLS_NUMBER = "903019700101123459"


NOON = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def at(seconds: int) -> datetime:
    """A moment in the life of an account: this many seconds after noon, 1 Jan 2026."""
    return NOON + timedelta(seconds=seconds)


def envelope(
    event_type: str,
    payload: dict,
    *,
    aggregate_id: UUID,
    occurred_at: datetime,
    event_id: UUID | None = None,
    version: int = 1,
) -> dict:
    """One event in the envelope every service on the platform sends."""
    return {
        "event_id": str(event_id or uuid4()),
        "event_type": event_type,
        "aggregate_id": str(aggregate_id),
        "occurred_at": occurred_at.isoformat().replace("+00:00", "Z"),
        "producer": ACCOUNT_SERVICE,
        "schema_version": version,
        "payload": payload,
    }


def account_opened(
    bank_account_id: UUID,
    account_number: str,
    *,
    occurred_at: datetime,
    event_id: UUID | None = None,
    version: int = 1,
) -> dict:
    """Account Service opened a bank account (always PENDING_ACTIVATION there)."""
    return envelope(
        ACCOUNT_OPENED,
        {
            "account_id": str(bank_account_id),
            "customer_id": str(uuid4()),
            "account_number": account_number,
        },
        aggregate_id=bank_account_id,
        occurred_at=occurred_at,
        event_id=event_id,
        version=version,
    )


def account_status_changed(
    bank_account_id: UUID,
    new_status: str,
    *,
    previous_status: str | None,
    occurred_at: datetime,
    event_id: UUID | None = None,
    version: int = 1,
) -> dict:
    return envelope(
        ACCOUNT_STATUS_CHANGED,
        {
            "account_id": str(bank_account_id),
            "previous_status": previous_status,
            "new_status": new_status,
        },
        aggregate_id=bank_account_id,
        occurred_at=occurred_at,
        event_id=event_id,
        version=version,
    )


def on_the_wire(message: object) -> bytes:
    """A message as it comes off the topic."""
    return json.dumps(message).encode("utf-8")


def deliver(handler, message: dict) -> None:
    """Hand a message to a handler the way the consumer does: decoded from the topic."""
    handler.handle(json.loads(on_the_wire(message)))


class DeadLetters:
    """Where the delivery keeps what it gives up on: it remembers each one it is handed."""

    def __init__(self, *, keeps: bool = True) -> None:
        self.kept: list[DeadLetter] = []
        self.keeps = keeps  # False: every message is "kept already"

    def record(self, dead_letter: DeadLetter) -> bool:
        self.kept.append(dead_letter)
        return self.keeps


def given_up_on(
    message: object,
    *,
    failure: Failure,
    reason: str,
    attempts: int = 1,
    offset: int = 0,
) -> DeadLetter:
    """The record the delivery keeps of a message it gave up on."""
    value = message if isinstance(message, str) else json.dumps(message)
    try:
        identity = identify(json.loads(value))
    except ValueError:
        identity = EventIdentity(None, None, None)  # not even JSON: nothing to go by
    return DeadLetter(
        event_id=identity.event_id,
        topic=ACCOUNT_EVENTS_TOPIC,
        partition=0,
        offset=offset,
        key=None,
        value=value,
        handler_name=HANDLER_NAME,
        event_type=identity.event_type,
        schema_version=identity.schema_version,
        failure=failure,
        reason=reason,
        attempts=attempts,
    )
