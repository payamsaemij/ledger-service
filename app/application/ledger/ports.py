"""Ports the use cases depend on (implemented since Issue 7).

The domain defines the repositories; the application layer adds the
transaction boundary they all share.
"""

from typing import Protocol, Self

from app.domain.ledger.accounts.repository import LedgerAccountRepository
from app.domain.ledger.journal.repository import JournalEntryRepository, PostingOperationRepository
from app.domain.ledger.reservations.repository import ReservationRepository


class OperationAlreadyRecordedError(Exception):
    """Another transaction recorded this operation id first.

    Raised by ``UnitOfWork.commit`` when the operation-id uniqueness
    constraint fires: the caller's transaction has been rolled back in
    full and it must re-read the recorded outcome.
    """


class ConcurrentUpdateError(Exception):
    """Another transaction changed a row this unit of work had loaded.

    Raised by ``UnitOfWork.commit`` or ``flush`` when an optimistic version
    check fails: the row was loaded WITHOUT a lock and someone else wrote
    it first. The transaction has been rolled back in full — retry from a
    fresh unit of work. A posting that locks its accounts (``get_locked``)
    can never hit this.
    """


class UnitOfWork(Protocol):
    """Transaction boundary of a posting.

    ``accounts``, ``journal``, ``operations`` and ``reservations`` exist only
    after ``__enter__``; resolve them inside the with-block, never from a
    unit of work that has exited. Whatever is staged is written together or
    not at all.
    """

    accounts: LedgerAccountRepository
    journal: JournalEntryRepository
    operations: PostingOperationRepository
    reservations: ReservationRepository

    def __enter__(self) -> Self: ...

    def __exit__(self, exc_type, exc_val, exc_tb) -> None: ...

    def flush(self) -> None:
        """Send what is staged to the database without committing it.

        The transaction stays open: the writes are invisible to everyone
        else and the locks are held until commit or rollback.
        """
        ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...
