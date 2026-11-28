"""Events as they arrive from Account Service, built the way that service builds them.

The envelope is the platform's contract (CONTRACT-C): see
``app/application/ledger/events/envelope.py``.
"""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

#: The topic Account Service announces its accounts on.
ACCOUNT_EVENTS_TOPIC = "account.events.v1"
ACCOUNT_SERVICE = "account-service"

ACCOUNT_OPENED = "account.opened"
ACCOUNT_STATUS_CHANGED = "account.status.changed"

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
) -> dict:
    """One event in the envelope every service on the platform sends."""
    return {
        "event_id": str(event_id or uuid4()),
        "event_type": event_type,
        "aggregate_id": str(aggregate_id),
        "occurred_at": occurred_at.isoformat().replace("+00:00", "Z"),
        "producer": ACCOUNT_SERVICE,
        "schema_version": 1,
        "payload": payload,
    }


def account_opened(
    bank_account_id: UUID,
    account_number: str,
    *,
    occurred_at: datetime,
    event_id: UUID | None = None,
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
    )


def account_status_changed(
    bank_account_id: UUID,
    new_status: str,
    *,
    previous_status: str | None,
    occurred_at: datetime,
    event_id: UUID | None = None,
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
    )


def on_the_wire(message: object) -> bytes:
    """A message as it comes off the topic."""
    return json.dumps(message).encode("utf-8")
