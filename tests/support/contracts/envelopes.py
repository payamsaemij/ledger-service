"""The two envelopes on the wire, as contracts (CONTRACT-C).

The platform's envelope is seven fields: what a producer wraps around what
happened. These models say, for each topic the ledger touches, which events
are on it and what each carries — and nothing else: a field a producer adds
is a change of contract, and so is one it drops. ``tests/support/contracts``
writes them out as JSON Schema for the services that cannot import this
repository's code.

``account.events.v1`` is Account Service's: what it publishes is read here
from that service's own code, not from what the ledger would like to get.
``ledger.events.v1`` is the ledger's own, and every event it announces is
checked against it before the topic sees it.
"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

#: Account Service's five statuses. ``CLOSING`` is the ledger's own and never travels.
AccountStatus = Literal["PENDING_ACTIVATION", "ACTIVE", "FROZEN", "BLOCKED", "CLOSED"]
#: What the ledger keeps its money in; it keeps no other.
Currency = Literal["IRR"]


class _Envelope(BaseModel):
    """The platform's event envelope (CONTRACT-C C1): exactly these fields."""

    model_config = ConfigDict(extra="forbid")

    #: The outbox row's id, minted when the event was recorded: one event to
    #: every consumer, however many times it is delivered.
    event_id: UUID
    #: The bank account the event is about, and the key the topic is partitioned by.
    aggregate_id: UUID
    occurred_at: datetime
    schema_version: Literal[1]


# --- account.events.v1: what Account Service publishes -----------------------


class AccountOpenedPayload(BaseModel):
    """A bank account was opened; it is `PENDING_ACTIVATION` there."""

    model_config = ConfigDict(extra="forbid")

    account_id: UUID
    customer_id: UUID
    account_number: str


class AccountStatusChangedPayload(BaseModel):
    """A bank account's status became ``new_status``. A close is a change to ``CLOSED``."""

    model_config = ConfigDict(extra="forbid")

    account_id: UUID
    previous_status: AccountStatus
    new_status: AccountStatus
    reason: str | None = None
    actor: UUID | None = None


class AccountOpened(_Envelope):
    event_type: Literal["account.opened"]
    producer: Literal["account-service"]
    payload: AccountOpenedPayload


class AccountStatusChanged(_Envelope):
    event_type: Literal["account.status.changed"]
    producer: Literal["account-service"]
    payload: AccountStatusChangedPayload


# --- ledger.events.v1: what the ledger announces -----------------------------


class LedgerAccountProvisionedPayload(BaseModel):
    """The ledger holds the financial account of a bank account: postings to its number are accepted."""

    model_config = ConfigDict(extra="forbid")

    account_id: UUID
    account_number: str
    control_code: str


class LedgerAccountProvisioningFailedPayload(BaseModel):
    """An ``account.opened`` the ledger could not act on. Announced once, never retried."""

    model_config = ConfigDict(extra="forbid")

    account_id: UUID
    account_number: str
    reason: str


class LedgerAccountClosingPayload(BaseModel):
    """The bank account was closed while funds were still in the ledger: money may now only leave it."""

    model_config = ConfigDict(extra="forbid")

    account_id: UUID
    account_number: str
    balance: int
    currency: Currency


class LedgerAccountProvisioned(_Envelope):
    event_type: Literal["ledger.account.provisioned"]
    producer: Literal["ledger-service"]
    payload: LedgerAccountProvisionedPayload


class LedgerAccountProvisioningFailed(_Envelope):
    event_type: Literal["ledger.account.provisioning_failed"]
    producer: Literal["ledger-service"]
    payload: LedgerAccountProvisioningFailedPayload


class LedgerAccountClosing(_Envelope):
    event_type: Literal["ledger.account.closing"]
    producer: Literal["ledger-service"]
    payload: LedgerAccountClosingPayload


AccountEnvelope = Annotated[AccountOpened | AccountStatusChanged, Field(discriminator="event_type")]
LedgerEnvelope = Annotated[
    LedgerAccountProvisioned | LedgerAccountProvisioningFailed | LedgerAccountClosing,
    Field(discriminator="event_type"),
]

#: What a message on each topic must look like.
ACCOUNT_EVENTS = TypeAdapter(AccountEnvelope)
LEDGER_EVENTS = TypeAdapter(LedgerEnvelope)


def described(envelope) -> dict:
    """The messages of a topic as a JSON Schema document."""
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        **TypeAdapter(envelope).json_schema(),
    }
