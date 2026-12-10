"""The outbox table: where the ledger's own events wait for the broker.

``SqlAlchemyEventRecorder`` is bound to ONE session — the one its unit of
work opened — so an event is committed with the change it describes, or
not at all. It keeps with each event the trace it was recorded in, for the
publisher to send with the record. ``SqlAlchemyEventOutbox`` belongs to the
background publisher and runs each of its statements in a transaction of
its own."""

import uuid
from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.application.ledger.events.ports import AbandonedOutboxEvent, PendingOutboxEvent
from app.infrastructure.db.models.outbox_event import OutboxEventModel
from app.infrastructure.tracing import trace_parent_of_the_span_open


class SqlAlchemyEventRecorder:
    """Appends to the outbox, in the caller's transaction."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record(self, event_type: str, aggregate_id: UUID, payload: Mapping[str, object]) -> None:
        # The id is minted here, once: it becomes the envelope's event_id, so
        # a publish that is retried can never look like a new event. The trace
        # is read before the statement runs, so it is the one the caller is in.
        self._session.execute(
            insert(OutboxEventModel).values(
                event_id=uuid.uuid4(),
                event_type=event_type,
                aggregate_id=aggregate_id,
                payload=dict(payload),
                trace_parent=trace_parent_of_the_span_open(),
            )
        )


class SqlAlchemyEventOutbox:
    """The background publisher's view of the outbox: a transaction per statement."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def fetch_unpublished(self, limit: int) -> list[PendingOutboxEvent]:
        with self._session_factory() as session:
            models = session.scalars(
                select(OutboxEventModel)
                .where(
                    OutboxEventModel.published_at.is_(None),
                    OutboxEventModel.abandoned_at.is_(None),
                )
                .order_by(OutboxEventModel.position)
                .limit(limit)
            ).all()
            return [
                PendingOutboxEvent(
                    event_id=model.event_id,
                    event_type=model.event_type,
                    aggregate_id=model.aggregate_id,
                    payload=model.payload,
                    created_at=model.created_at,
                    trace_parent=model.trace_parent,
                    publish_attempts=model.publish_attempts,
                )
                for model in models
            ]

    def mark_published(self, event_id: UUID) -> None:
        with self._session_factory() as session, session.begin():
            session.execute(
                update(OutboxEventModel)
                .where(OutboxEventModel.event_id == event_id, OutboxEventModel.published_at.is_(None))
                .values(published_at=func.now())
            )

    def record_failure(self, event_id: UUID, error: str) -> None:
        self._count_failure(event_id, error, set_aside=False)

    def abandon(self, event_id: UUID, error: str) -> None:
        self._count_failure(event_id, error, set_aside=True)

    def _count_failure(self, event_id: UUID, error: str, *, set_aside: bool) -> None:
        """One failed attempt more, with its reason; only a row that still waits changes."""
        values: dict[str, object] = {
            "publish_attempts": OutboxEventModel.publish_attempts + 1,
            "last_error": error,
        }
        if set_aside:
            values["abandoned_at"] = func.now()
        with self._session_factory() as session, session.begin():
            session.execute(
                update(OutboxEventModel)
                .where(OutboxEventModel.event_id == event_id, OutboxEventModel.published_at.is_(None))
                .values(**values)
            )

    def abandoned(self) -> tuple[AbandonedOutboxEvent, ...]:
        with self._session_factory() as session:
            models = session.scalars(
                select(OutboxEventModel)
                .where(OutboxEventModel.abandoned_at.is_not(None))
                .order_by(OutboxEventModel.position)
            ).all()
            return tuple(
                AbandonedOutboxEvent(
                    event_id=model.event_id,
                    event_type=model.event_type,
                    aggregate_id=model.aggregate_id,
                    payload=model.payload,
                    created_at=model.created_at,
                    publish_attempts=model.publish_attempts,
                    abandoned_at=model.abandoned_at,
                    last_error=model.last_error,
                )
                for model in models
            )

    def requeue_abandoned(self) -> int:
        with self._session_factory() as session, session.begin():
            result = session.execute(
                update(OutboxEventModel)
                .where(OutboxEventModel.abandoned_at.is_not(None))
                .values(abandoned_at=None)
            )
        return int(result.rowcount or 0)
