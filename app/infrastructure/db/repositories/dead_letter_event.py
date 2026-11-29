"""The dead letters: kept whole until they are replayed.

``SqlAlchemyDeadLetterStore`` runs each of its statements in a transaction
of its own. The consumer's delivery policy keeps a message here after the
handler's own transaction has ended, and commits the offset only once the
dead letter is committed; the replay stamps a dead letter after its
handler has returned."""

from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.application.ledger.events.ports import DeadLetter, Failure, KeptDeadLetter
from app.infrastructure.db.models.dead_letter_event import DeadLetterEventModel


class SqlAlchemyDeadLetterStore:
    """The dead letters, for the delivery policy and for the replay."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def record(self, dead_letter: DeadLetter) -> bool:
        """Keep the message unless it is kept already."""
        with self._session_factory() as session, session.begin():
            kept = session.scalars(
                insert(DeadLetterEventModel)
                .values(
                    event_id=dead_letter.event_id,
                    topic=dead_letter.topic,
                    partition=dead_letter.partition,
                    topic_offset=dead_letter.offset,
                    handler_name=dead_letter.handler_name,
                    event_type=dead_letter.event_type,
                    schema_version=dead_letter.schema_version,
                    key=dead_letter.key,
                    value=dead_letter.value,
                    failure=dead_letter.failure.value,
                    reason=dead_letter.reason,
                    attempts=dead_letter.attempts,
                )
                # Whatever makes it the same message — its event id, or where it
                # came from — has kept it already: nothing to do, nothing fails.
                .on_conflict_do_nothing()
                .returning(DeadLetterEventModel.dead_letter_id)
            ).one_or_none()
        return kept is not None

    def pending(self, limit: int) -> tuple[KeptDeadLetter, ...]:
        with self._session_factory() as session:
            models = session.scalars(
                select(DeadLetterEventModel)
                .where(DeadLetterEventModel.replayed_at.is_(None))
                .order_by(DeadLetterEventModel.failed_at, DeadLetterEventModel.dead_letter_id)
                .limit(limit)
            ).all()
            return tuple(self._view(model) for model in models)

    def mark_replayed(self, dead_letter_id: UUID) -> None:
        with self._session_factory() as session, session.begin():
            session.execute(
                update(DeadLetterEventModel)
                .where(
                    DeadLetterEventModel.dead_letter_id == dead_letter_id,
                    DeadLetterEventModel.replayed_at.is_(None),
                )
                .values(
                    replay_attempts=DeadLetterEventModel.replay_attempts + 1,
                    last_replay_at=func.now(),
                    last_error=None,
                    replayed_at=func.now(),
                )
            )

    def mark_replay_failed(self, dead_letter_id: UUID, error: str) -> None:
        with self._session_factory() as session, session.begin():
            session.execute(
                update(DeadLetterEventModel)
                .where(
                    DeadLetterEventModel.dead_letter_id == dead_letter_id,
                    DeadLetterEventModel.replayed_at.is_(None),
                )
                .values(
                    replay_attempts=DeadLetterEventModel.replay_attempts + 1,
                    last_replay_at=func.now(),
                    last_error=error,
                )
            )

    @staticmethod
    def _view(model: DeadLetterEventModel) -> KeptDeadLetter:
        return KeptDeadLetter(
            dead_letter_id=model.dead_letter_id,
            event_id=model.event_id,
            event_type=model.event_type,
            schema_version=model.schema_version,
            handler_name=model.handler_name,
            topic=model.topic,
            partition=model.partition,
            offset=model.topic_offset,
            value=model.value,
            failure=Failure(model.failure),
            reason=model.reason,
            attempts=model.attempts,
            failed_at=model.failed_at,
            replay_attempts=model.replay_attempts,
            last_error=model.last_error,
        )
