"""SQLAlchemy unit of work — one database transaction around a posting.

Repository attributes exist only after ``__enter__`` (they are bound to the
session opened there); resolve them inside the with-block, never from a unit
of work that has already exited. Whatever the repositories staged is flushed
and committed together by ``commit``; leaving the block any other way rolls
it back, so a posting can never be half-written.

Error translation (the application layer must not see SQLAlchemy): when the
commit hits the operation-id uniqueness, the caller learns it lost a race
through ``OperationAlreadyRecordedError`` and replays the recorded outcome.
Every other database error is rolled back and re-raised as is.
"""

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.application.ledger.ports import OperationAlreadyRecordedError, UnitOfWork
from app.infrastructure.db.repositories import (
    SqlAlchemyJournalEntryRepository,
    SqlAlchemyLedgerAccountRepository,
    SqlAlchemyPostingOperationRepository,
)

#: The two constraints that can only fire because another transaction already
#: recorded this operation id (as posted or as rejected).
_ALREADY_RECORDED_CONSTRAINTS = frozenset(
    {"uq_journal_entries_operation_id", "pk_posting_operations"}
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
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        # Closing an uncommitted session rolls its transaction back.
        if self._session is not None:
            self._session.close()
        self._session = None

    def commit(self) -> None:
        session = self._require_session()
        try:
            session.commit()
        except IntegrityError as error:
            session.rollback()
            if _violated_constraint(error) in _ALREADY_RECORDED_CONSTRAINTS:
                raise OperationAlreadyRecordedError(
                    "another transaction recorded this operation id first"
                ) from error
            raise
        except SQLAlchemyError:
            session.rollback()
            raise

    def rollback(self) -> None:
        self._require_session().rollback()

    def _require_session(self) -> Session:
        if self._session is None:
            raise RuntimeError("the unit of work is not open: use it inside a with-block")
        return self._session
