"""The ports of the events that cross the ledger's boundary.

- The OUTBOX, through which the ledger announces its own events: written
  inside a unit of work (``EventRecorder``), drained outside any unit of
  work by the background publisher (``EventOutbox`` over an ``EventBroker``).
- The INBOX (``ProcessedEventLog``), through which the ledger recognises an
  event it has already processed, so a redelivered one has no effect twice.
- The events that arrived before the account they belong to
  (``DeferredAccountEvents``), which wait there until it exists.
- The DEAD LETTERS (``DeadLetterRecorder`` to keep one, ``DeadLetterStore``
  to find and replay them): the messages the consumer gave up on, kept
  whole until they are applied.

The unit of work (``app.application.ledger.ports``) carries the three that
must be written in a transaction; the publisher, the consumer's delivery
policy and the replay use the others, each in transactions of their own.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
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
    """A status event that reached the ledger before the account it talks about.

    ``payload`` is the status change in the terms the ledger applies it in:
    ``account_id`` and ``new_status``. Whatever version said it, it was
    settled when the event arrived — not when it is applied.
    """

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
class AbandonedOutboxEvent:
    """An outbox row the publisher set aside, as an operator finds it."""

    event_id: UUID
    event_type: str
    aggregate_id: UUID
    payload: Mapping[str, object]
    created_at: datetime
    publish_attempts: int
    abandoned_at: datetime
    #: Why the publisher gave up on it.
    last_error: str


@dataclass(frozen=True, slots=True)
class PendingOutboxEvent:
    """An unpublished outbox row, as the background publisher sees it."""

    event_id: UUID
    event_type: str
    aggregate_id: UUID
    payload: Mapping[str, object]
    created_at: datetime
    publish_attempts: int
    #: The trace the event was recorded in, as W3C writes a ``traceparent``;
    #: ``None`` where no span was open when it was recorded.
    trace_parent: str | None = None


class EventOutbox(Protocol):
    """The background publisher's view of the outbox, in transactions of its own."""

    def fetch_unpublished(self, limit: int) -> list[PendingOutboxEvent]:
        """The rows that wait to be published, oldest first, at most ``limit``.

        An abandoned row does not wait: it was set aside, until it is
        re-queued.
        """
        ...

    def mark_published(self, event_id: UUID) -> None: ...

    def record_failure(self, event_id: UUID, error: str) -> None:
        """Count one failed publish of a row that goes on waiting, and keep why."""
        ...

    def abandon(self, event_id: UUID, error: str) -> None:
        """Count one failed publish and set the row aside.

        For an event the broker will never take as it is: the row stays in
        the outbox, with the reason, until it is re-queued.
        """
        ...

    def requeue_abandoned(self) -> int:
        """Every abandoned row back to waiting; returns how many there were."""
        ...

    def abandoned(self) -> tuple[AbandonedOutboxEvent, ...]:
        """What the publisher set aside, oldest first — for an operator to look at."""
        ...


class EventBroker(Protocol):
    """Publish port over the broker (acks=all).

    Raises ``EventUnpublishableError`` when the event itself cannot be
    published and never will be as it is: the publisher sets its row aside.
    Raises anything else when the broker could not take the event now: the
    publisher counts a failed attempt and the row is retried for as long as
    it takes. The application never crashes because of a broker outage.

    ``trace_parent`` is the trace the event was recorded in: it travels in
    the record's ``traceparent`` header, and the service that consumes the
    event processes it in that trace. Where the event kept none, the record
    carries none.
    """

    def publish(
        self,
        topic: str,
        key: str,
        envelope: Mapping[str, object],
        *,
        trace_parent: str | None = None,
    ) -> None: ...


class Failure(str, Enum):
    """Why the ledger gave up on a message."""

    UNPROCESSABLE = "UNPROCESSABLE"
    RETRIES_EXHAUSTED = "RETRIES_EXHAUSTED"


@dataclass(frozen=True, slots=True)
class DeadLetter:
    """A message the consumer gave up on, on its way to where such messages are kept.

    ``value`` is the message as it arrived. The rest says where it came
    from, what it claimed to be, and why it ended here; ``attempts`` is how
    many deliveries it had. ``event_id`` is ``None`` when the message did
    not carry a usable one — it is recognised by where it came from then.
    """

    event_id: UUID | None
    topic: str
    partition: int
    offset: int
    key: str | None
    value: str
    #: The handler that gave up on it (its inbox identity).
    handler_name: str
    event_type: str | None
    schema_version: int | None
    failure: Failure
    reason: str
    attempts: int


class DeadLetterRecorder(Protocol):
    """Where a message the consumer gave up on is kept, in a transaction of its own.

    ``True`` when this call kept it. ``False`` when it is kept already —
    the same message, delivered again — and there is nothing to do.
    """

    def record(self, dead_letter: DeadLetter) -> bool: ...


@dataclass(frozen=True, slots=True)
class KeptDeadLetter:
    """A dead letter as the replay and an operator find it: kept, and not applied yet."""

    dead_letter_id: UUID
    event_id: UUID | None
    event_type: str | None
    schema_version: int | None
    #: The handler that gave up on it, and where the message came from.
    handler_name: str
    topic: str
    partition: int
    offset: int
    #: The message as it arrived.
    value: str
    failure: Failure
    reason: str
    attempts: int
    failed_at: datetime
    replay_attempts: int
    last_error: str | None


class DeadLetterStore(DeadLetterRecorder, Protocol):
    """The dead letters, for the replay: what is kept and was not applied."""

    def pending(self, limit: int) -> tuple[KeptDeadLetter, ...]:
        """Kept first and not applied yet, oldest first, at most ``limit``."""
        ...

    def mark_replayed(self, dead_letter_id: UUID) -> None:
        """A replay handled it: it is applied, or was applied already."""

    def mark_replay_failed(self, dead_letter_id: UUID, error: str) -> None:
        """A replay failed: the message goes on waiting, with why."""

__all__ = [
    "AbandonedOutboxEvent",
    "DeadLetter",
    "DeadLetterRecorder",
    "DeadLetterStore",
    "DeferredAccountEvent",
    "DeferredAccountEvents",
    "EventBroker",
    "EventOutbox",
    "EventRecorder",
    "Failure",
    "KeptDeadLetter",
    "PendingOutboxEvent",
    "ProcessedEventLog",
]
