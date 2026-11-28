"""The event tables: the ledger's outbox, its inbox, and events waiting for an account.

The first three classes are bound to ONE session — the one their unit of
work opened — so what they write is committed with the change it belongs
to, or not at all. ``SqlAlchemyEventOutbox`` belongs to the background
publisher and runs each of its statements in a transaction of its own.
"""

import uuid
from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.application.ledger.ports import DeferredAccountEvent, PendingOutboxEvent
from app.infrastructure.db.models.events import (
    DeferredAccountEventModel,
    OutboxEventModel,
    ProcessedEventModel,
)


class SqlAlchemyEventRecorder:
    """Appends to the outbox, in the caller's transaction."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record(self, event_type: str, aggregate_id: UUID, payload: Mapping[str, object]) -> None:
        # The id is minted here, once: it becomes the envelope's event_id, so
        # a publish that is retried can never look like a new event.
        self._session.execute(
            insert(OutboxEventModel).values(
                event_id=uuid.uuid4(),
                event_type=event_type,
                aggregate_id=aggregate_id,
                payload=dict(payload),
            )
        )


class SqlAlchemyProcessedEvents:
    """The inbox, in the caller's transaction: one statement decides and remembers."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record(self, event_id: UUID, *, handler_name: str, note: str | None = None) -> bool:
        remembered = self._session.scalars(
            insert(ProcessedEventModel)
            .values(event_id=event_id, handler_name=handler_name, note=note)
            .on_conflict_do_nothing(index_elements=["event_id"])
            .returning(ProcessedEventModel.event_id)
        ).one_or_none()
        return remembered is not None


class SqlAlchemyDeferredAccountEvents:
    """Status events waiting for their account, in the caller's transaction."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(
        self,
        event_id: UUID,
        *,
        account_id: UUID,
        occurred_at: datetime,
        payload: Mapping[str, object],
    ) -> None:
        self._session.execute(
            insert(DeferredAccountEventModel).values(
                event_id=event_id,
                account_id=account_id,
                occurred_at=occurred_at,
                payload=dict(payload),
            )
        )

    def waiting_for(self, account_id: UUID) -> tuple[DeferredAccountEvent, ...]:
        models = self._session.scalars(
            select(DeferredAccountEventModel)
            .where(
                DeferredAccountEventModel.account_id == account_id,
                DeferredAccountEventModel.applied_at.is_(None),
            )
            .order_by(DeferredAccountEventModel.occurred_at, DeferredAccountEventModel.event_id)
        ).all()
        return tuple(
            DeferredAccountEvent(
                event_id=model.event_id,
                account_id=model.account_id,
                occurred_at=model.occurred_at,
                payload=model.payload,
                received_at=model.received_at,
            )
            for model in models
        )

    def mark_applied(self, event_id: UUID, *, note: str | None = None) -> None:
        # Stamped by the database's own clock, and only once.
        self._session.execute(
            update(DeferredAccountEventModel)
            .where(
                DeferredAccountEventModel.event_id == event_id,
                DeferredAccountEventModel.applied_at.is_(None),
            )
            .values(applied_at=func.now(), note=note)
        )


class SqlAlchemyEventOutbox:
    """The background publisher's view of the outbox: a transaction per statement."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def fetch_unpublished(self, limit: int) -> list[PendingOutboxEvent]:
        with self._session_factory() as session:
            models = session.scalars(
                select(OutboxEventModel)
                .where(OutboxEventModel.published_at.is_(None))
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

    def record_failure(self, event_id: UUID) -> None:
        with self._session_factory() as session, session.begin():
            session.execute(
                update(OutboxEventModel)
                .where(OutboxEventModel.event_id == event_id)
                .values(publish_attempts=OutboxEventModel.publish_attempts + 1)
            )
