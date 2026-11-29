"""HTTP schemas of the event-delivery API: what was given up on, and the way back."""

from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel

from app.application.ledger.events.ports import AbandonedOutboxEvent, Failure, KeptDeadLetter


class DeadLetterRead(BaseModel):
    """A message the consumer gave up on, kept whole until a replay takes it."""

    dead_letter_id: UUID
    event_id: UUID | None
    event_type: str | None
    schema_version: int | None
    failure: Failure
    #: Why the consumer gave up on it.
    reason: str
    attempts: int
    handler_name: str
    topic: str
    partition: int
    offset: int
    #: The message as it arrived.
    value: str
    failed_at: datetime
    replay_attempts: int
    #: Why the last replay failed; ``None`` until one did, or if none failed.
    last_error: str | None


class ReplayRead(BaseModel):
    """What one replay of the dead letters came to."""

    #: Handled — or found already processed. No longer waiting.
    replayed: int
    #: Failed again; they go on waiting.
    still_waiting: int


class AbandonedEventRead(BaseModel):
    """An event the publisher set aside, waiting to be re-queued."""

    event_id: UUID
    event_type: str
    aggregate_id: UUID
    payload: dict[str, object]
    created_at: datetime
    publish_attempts: int
    abandoned_at: datetime
    last_error: str | None


class RequeueRead(BaseModel):
    """How many abandoned events went back to waiting for the publisher."""

    requeued: int


def to_dead_letter_read(kept: KeptDeadLetter) -> DeadLetterRead:
    return DeadLetterRead(
        dead_letter_id=kept.dead_letter_id,
        event_id=kept.event_id,
        event_type=kept.event_type,
        schema_version=kept.schema_version,
        failure=kept.failure,
        reason=kept.reason,
        attempts=kept.attempts,
        handler_name=kept.handler_name,
        topic=kept.topic,
        partition=kept.partition,
        offset=kept.offset,
        value=kept.value,
        failed_at=_utc(kept.failed_at),
        replay_attempts=kept.replay_attempts,
        last_error=kept.last_error,
    )


def to_abandoned_event_read(event: AbandonedOutboxEvent) -> AbandonedEventRead:
    return AbandonedEventRead(
        event_id=event.event_id,
        event_type=event.event_type,
        aggregate_id=event.aggregate_id,
        payload=dict(event.payload),
        created_at=_utc(event.created_at),
        publish_attempts=event.publish_attempts,
        abandoned_at=_utc(event.abandoned_at),
        last_error=event.last_error,
    )


def _utc(moment: datetime) -> datetime:
    """The connection may hand back the timestamp in the server's zone; the API speaks UTC."""
    return moment.astimezone(UTC)
