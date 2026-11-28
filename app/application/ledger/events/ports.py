"""The ports of the events that cross the ledger's boundary.

- The OUTBOX, through which the ledger announces its own events: written
  inside a unit of work (``EventRecorder``), drained outside any unit of
  work by the background publisher (``EventOutbox`` over an ``EventBroker``).
- The INBOX (``ProcessedEventLog``), through which the ledger recognises an
  event it has already processed, so a redelivered one has no effect twice.
- The events that arrived before the account they belong to
  (``DeferredAccountEvents``), which wait there until it exists.

The unit of work (``app.application.ledger.ports``) carries the three that
must be written in a transaction; the publisher uses the other two.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID


class EventRecorder(Protocol):
    """Transactional outbox: one row per event the ledger announces.

    The row is written in the SAME transaction as the change it describes,
    so an event can never describe something that did not happen. A
    background publisher drains the outbox to Kafka afterwards
    (at-least-once delivery).
    """

    def record(self, event_type: str, aggregate_id: UUID, payload: Mapping[str, object]) -> None:
        """Append one event, bound to the current unit of work."""
        ...


class ProcessedEventLog(Protocol):
    """Transactional inbox: the consumer's ledger of the events it processed.

    Call it in the SAME transaction as the event's effect: ``True`` means
    the id had not been seen and is now recorded, ``False`` means the event
    is a redelivery. A rolled-back transaction takes the record with it, so
    an effect that did not happen is never remembered as done.
    """

    def record(self, event_id: UUID, *, handler_name: str, note: str | None = None) -> bool:
        """Try to remember ``event_id``; ``False`` when it is already remembered."""
        ...


@dataclass(frozen=True, slots=True)
class DeferredAccountEvent:
    """A status event that reached the ledger before the account it talks about."""

    event_id: UUID
    account_id: UUID
    occurred_at: datetime
    payload: Mapping[str, object]
    #: When the ledger took the event in; set by the store.
    received_at: datetime


class DeferredAccountEvents(Protocol):
    """Where an event that came too early waits for its account.

    Account Service names an account by its id there, and only the event
    of its opening carries the number the ledger files it under. A status
    event that arrives first is kept here, and applied the moment the
    account is provisioned.
    """

    def add(
        self,
        event_id: UUID,
        *,
        account_id: UUID,
        occurred_at: datetime,
        payload: Mapping[str, object],
    ) -> None: ...

    def waiting_for(self, account_id: UUID) -> tuple[DeferredAccountEvent, ...]:
        """The account's events that are not applied yet, oldest first."""
        ...

    def mark_applied(self, event_id: UUID, *, note: str | None = None) -> None: ...


@dataclass(frozen=True, slots=True)
class PendingOutboxEvent:
    """An unpublished outbox row, as the background publisher sees it."""

    event_id: UUID
    event_type: str
    aggregate_id: UUID
    payload: Mapping[str, object]
    created_at: datetime
    publish_attempts: int


class EventOutbox(Protocol):
    """The background publisher's view of the outbox, in transactions of its own."""

    def fetch_unpublished(self, limit: int) -> list[PendingOutboxEvent]:
        """Oldest unpublished rows first, at most ``limit``."""
        ...

    def mark_published(self, event_id: UUID) -> None: ...

    def record_failure(self, event_id: UUID) -> None: ...


class EventBroker(Protocol):
    """Publish port over the broker (acks=all).

    Raises on any failure — the publisher then counts a failed attempt and
    retries the row on a later cycle; the application never crashes because
    of a broker outage.
    """

    def publish(self, topic: str, key: str, envelope: Mapping[str, object]) -> None: ...

__all__ = [
    "DeferredAccountEvent",
    "DeferredAccountEvents",
    "EventBroker",
    "EventOutbox",
    "EventRecorder",
    "PendingOutboxEvent",
    "ProcessedEventLog",
]
