"""SQLAlchemy unit of work — one database transaction around a posting.

The repositories and the event ports exist only after ``__enter__`` (they
are bound to the session opened there); resolve them inside the with-block,
never from a unit of work that has already exited. Whatever they staged is
flushed and committed together by ``commit``; leaving the block any other
way rolls it back, so a posting can never be half-written, and an event is
never announced or remembered without the change it belongs to.

Error translation (the application layer must not see SQLAlchemy): when the
commit hits the operation-id uniqueness, the caller learns it lost a race
through ``OperationAlreadyRecordedError`` and replays the recorded outcome;
when an optimistic version check fails, it learns that through
``ConcurrentUpdateError``. Every error rolls the transaction back, and every
other database error is re-raised as is.
"""

from collections.abc import Callable

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from app.application.ledger.exceptions import ConcurrentUpdateError, OperationAlreadyRecordedError
from app.application.ledger.ports import UnitOfWork
from app.infrastructure.db.repositories import (
    SqlAlchemyDeferredAccountEvents,
    SqlAlchemyEventRecorder,
    SqlAlchemyJournalEntryRepository,
    SqlAlchemyLedgerAccountRepository,
    SqlAlchemyPostingOperationRepository,
    SqlAlchemyProcessedEvents,
    SqlAlchemyReservationRepository,
)

#: The constraints that can only fire because another transaction already
#: recorded this operation id (a posting, a rejection, or a placed hold).
_ALREADY_RECORDED_CONSTRAINTS = frozenset(
    {
        "uq_journal_entries_operation_id",
        "pk_posting_operations",
        "uq_reservations_operation_id",
    }
)


def _violated_constraint(error: IntegrityError) -> str | None:
    return getattr(getattr(error.orig, "diag", None), "constraint_name", None)


class SqlAlchemyUnitOfWork(UnitOfWork):
    """Groups the ledger repositories under one database transaction."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory
        self._session: Session | None = None

    def __enter__(self) -> SqlAlchemyUnitOfWork:
        self._session = self._session_factory()
        self.accounts = SqlAlchemyLedgerAccountRepository(self._session)
        self.journal = SqlAlchemyJournalEntryRepository(self._session)
        self.operations = SqlAlchemyPostingOperationRepository(self._session)
        self.reservations = SqlAlchemyReservationRepository(self._session)
        self.events = SqlAlchemyEventRecorder(self._session)
        self.inbox = SqlAlchemyProcessedEvents(self._session)
        self.deferred = SqlAlchemyDeferredAccountEvents(self._session)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        # Closing an uncommitted session rolls its transaction back.
        if self._session is not None:
            self._session.close()
        self._session = None

    def flush(self) -> None:
        self._guarded(lambda session: session.flush())

    def commit(self) -> None:
        self._guarded(lambda session: session.commit())

    def rollback(self) -> None:
        self._require_session().rollback()

    def _guarded(self, action: Callable[[Session], None]) -> None:
        """Run a flush or a commit, rolling back and translating every failure."""
        session = self._require_session()
        try:
            action(session)
        except IntegrityError as error:
            session.rollback()
            if _violated_constraint(error) in _ALREADY_RECORDED_CONSTRAINTS:
                raise OperationAlreadyRecordedError(
                    "another transaction recorded this operation id first"
                ) from error
            raise
        except StaleDataError as error:
            session.rollback()
            raise ConcurrentUpdateError(
                "a row this unit of work had loaded was changed by another"
                " transaction; retry from a fresh unit of work"
            ) from error
        except SQLAlchemyError:
            session.rollback()
            raise

    def _require_session(self) -> Session:
        if self._session is None:
            raise RuntimeError("the unit of work is not open: use it inside a with-block")
        return self._session
