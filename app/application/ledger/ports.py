"""Ports the use cases depend on (implemented since Issue 7).

The domain defines the repositories; the application layer adds the
transaction boundary they all share (``UnitOfWork``) — which also opens
the three event ports that must be written in the same transaction as the
change they belong to; those, and the publisher's, are defined with the
event use cases in ``app.application.ledger.events.ports``.
"""

from typing import Protocol, Self

from app.application.ledger.events.ports import (
    DeferredAccountEvents,
    EventRecorder,
    ProcessedEventLog,
)

# Re-exported: these two errors were defined here until the application got
# its own ``exceptions`` module, and the unit of work's contract raises them.
from app.application.ledger.exceptions import (
    ConcurrentUpdateError,
    OperationAlreadyRecordedError,
)
from app.domain.ledger.accounts.repository import LedgerAccountRepository
from app.domain.ledger.journal.repository import (
    JournalEntryRepository,
    PostingOperationRepository,
)
from app.domain.ledger.reservations.repository import ReservationRepository


class UnitOfWork(Protocol):
    """Transaction boundary of a posting.

    The repositories and the event ports exist only after ``__enter__``;
    resolve them inside the with-block, never from a unit of work that has
    exited. Whatever is staged is written together or not at all.
    """

    accounts: LedgerAccountRepository
    journal: JournalEntryRepository
    operations: PostingOperationRepository
    reservations: ReservationRepository
    events: EventRecorder
    inbox: ProcessedEventLog
    deferred: DeferredAccountEvents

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

__all__ = ["ConcurrentUpdateError", "OperationAlreadyRecordedError", "UnitOfWork"]
