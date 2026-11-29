"""What the ledger announces about its accounts on ``ledger.events.v1``.

Each event is recorded in the outbox in the SAME transaction as the change
it describes and published afterwards, so it can never describe something
that did not happen. The key on the topic is the Account Service
bank-account id: every event about one bank account lands in order.

- ``ledger.account.provisioned``: the ledger holds the financial account of
  a bank account, and postings to its number are accepted.
- ``ledger.account.provisioning_failed``: an ``account.opened`` the ledger
  could not act on. Sent once, with the reason; the ledger does not retry
  what would fail the same way again.
- ``ledger.account.closing``: Account Service closed the bank account while
  funds were still in the ledger. Money can now only leave the account, and
  the ledger account is closed by the posting that empties it.

Event versions. Every event leaves in version 1 of its contract, as
``PUBLISHED_VERSIONS`` says. A payload never changes under the version it
was published with — a consumer may have learned its exact shape — so
changing one means a new version there and consumers that speak it.
"""

from uuid import UUID

from app.application.ledger.events.envelope import SCHEMA_VERSION, build_envelope
from app.application.ledger.events.ports import EventRecorder, PendingOutboxEvent
from app.application.ledger.exceptions import EventUnpublishableError
from app.domain.ledger.accounts.account import LedgerAccount

PRODUCER_NAME = "ledger-service"

ACCOUNT_PROVISIONED = "ledger.account.provisioned"
ACCOUNT_PROVISIONING_FAILED = "ledger.account.provisioning_failed"
ACCOUNT_CLOSING = "ledger.account.closing"

#: The version of the contract each event the ledger announces is published in.
PUBLISHED_VERSIONS: dict[str, int] = {
    ACCOUNT_PROVISIONED: SCHEMA_VERSION,
    ACCOUNT_PROVISIONING_FAILED: SCHEMA_VERSION,
    ACCOUNT_CLOSING: SCHEMA_VERSION,
}


def envelope_of(row: PendingOutboxEvent) -> dict[str, object]:
    """Wrap an outbox row of the ledger's in the wire envelope.

    ``event_id`` is the id minted when the row was written, so a publish
    that is retried is the same event to every consumer.

    Raises ``EventUnpublishableError`` for an event type no version is
    declared for: without one, nothing can say which contract the event has.
    """
    try:
        version = PUBLISHED_VERSIONS[row.event_type]
    except KeyError:
        raise EventUnpublishableError(
            f"no version is declared for the event type {row.event_type!r}"
        ) from None
    return build_envelope(
        event_id=row.event_id,
        event_type=row.event_type,
        aggregate_id=row.aggregate_id,
        occurred_at=row.created_at,
        payload=row.payload,
        producer=PRODUCER_NAME,
        schema_version=version,
    )


def record_account_provisioned(recorder: EventRecorder, account: LedgerAccount) -> None:
    """The ledger now holds the financial account of a bank account."""
    recorder.record(
        ACCOUNT_PROVISIONED,
        account.bank_account_id,
        {
            "account_id": str(account.bank_account_id),
            "account_number": str(account.reference),
            "control_code": account.control_code,
        },
    )


def record_provisioning_failed(
    recorder: EventRecorder,
    *,
    bank_account_id: UUID,
    account_number: str,
    reason: str,
) -> None:
    """An ``account.opened`` the ledger could not act on."""
    recorder.record(
        ACCOUNT_PROVISIONING_FAILED,
        bank_account_id,
        {
            "account_id": str(bank_account_id),
            "account_number": account_number,
            "reason": reason,
        },
    )


def record_account_closing(recorder: EventRecorder, account: LedgerAccount) -> None:
    """The bank account is closed at Account Service; funds are still in the ledger."""
    recorder.record(
        ACCOUNT_CLOSING,
        account.bank_account_id,
        {
            "account_id": str(account.bank_account_id),
            "account_number": str(account.reference),
            "balance": account.balance.amount,
            "currency": account.currency.value,
        },
    )
