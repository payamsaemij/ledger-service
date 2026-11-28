"""Status events that reached the ledger before the account they name.

``SqlAlchemyDeferredAccountEvents`` is bound to ONE session — the one its
unit of work opened — so an event is deferred, found again or stamped
applied in the caller's transaction."""

from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.ledger.events.ports import DeferredAccountEvent
from app.infrastructure.db.models.deferred_account_event import DeferredAccountEventModel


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
