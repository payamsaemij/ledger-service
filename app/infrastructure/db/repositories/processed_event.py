"""The inbox table: the ledger's memory of the events it has processed.

``SqlAlchemyProcessedEvents`` is bound to ONE session — the one its unit of
work opened — so an event is remembered in the same transaction as its
effect, or not at all: one statement decides and remembers."""

from uuid import UUID

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.infrastructure.db.models.processed_event import ProcessedEventModel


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
