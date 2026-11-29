"""A second version of the account events, and a ledger that speaks it.

No second version of an Account Service event exists yet. The one here is
the tests' own: it says what version 1 says under other names, the way a
real new version would. It stands for the day Account Service is upgraded
before the ledger is — the tests of event versions and of dead-letter
replays need a ledger that cannot speak an event, and one that can.
"""

from dataclasses import replace
from uuid import UUID, uuid4

from app.application.ledger.events.account_events import (
    ACCOUNT_OPENED,
    ACCOUNT_STATUS_CHANGED,
    AccountLifecycleHandler,
)
from app.application.ledger.events.envelope import Event
from tests.support.events import envelope


def opening_v2(bank_account_id: UUID, number: str, *, occurred_at) -> dict:
    """``account.opened`` as version 2 says it: the account is ``account``, its number ``number``."""
    return envelope(
        ACCOUNT_OPENED,
        {"account": str(bank_account_id), "number": number, "customer": str(uuid4())},
        aggregate_id=bank_account_id,
        occurred_at=occurred_at,
        version=2,
    )


def status_changed_v2(bank_account_id: UUID, status: str, *, occurred_at) -> dict:
    """``account.status.changed`` as version 2 says it."""
    return envelope(
        ACCOUNT_STATUS_CHANGED,
        {"account": str(bank_account_id), "status": status},
        aggregate_id=bank_account_id,
        occurred_at=occurred_at,
        version=2,
    )


def _opened_in_version_2(handler: AccountLifecycleHandler, event: Event) -> None:
    said_as_in_version_1 = replace(
        event,
        payload={"account_id": event.payload["account"], "account_number": event.payload["number"]},
    )
    AccountLifecycleHandler._account_opened(handler, said_as_in_version_1)


def _status_changed_in_version_2(handler: AccountLifecycleHandler, event: Event) -> None:
    said_as_in_version_1 = replace(
        event,
        payload={"account_id": event.payload["account"], "new_status": event.payload["status"]},
    )
    AccountLifecycleHandler._account_status_changed(handler, said_as_in_version_1)


class ALedgerThatSpeaksVersion2(AccountLifecycleHandler):
    """The same ledger after an upgrade taught it version 2 of both events."""

    SUPPORTED = {
        **AccountLifecycleHandler.SUPPORTED,
        (ACCOUNT_OPENED, 2): _opened_in_version_2,
        (ACCOUNT_STATUS_CHANGED, 2): _status_changed_in_version_2,
    }
