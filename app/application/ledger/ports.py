"""Ports the posting use case depends on (implemented in Issues 7-8).

The domain defines the repositories; the application layer adds the
transaction boundary they all share.
"""

from typing import Protocol, Self

from app.domain.ledger.repository import (
    JournalEntryRepository,
    LedgerAccountRepository,
    PostingOperationRepository,
)


class OperationAlreadyRecordedError(Exception):
    """Another transaction recorded this operation id first.

    Raised by ``UnitOfWork.commit`` when the operation-id uniqueness
    constraint fires: the caller's transaction has been rolled back in
    full and it must re-read the recorded outcome.
    """


class UnitOfWork(Protocol):
    """Transaction boundary of a posting.

    ``accounts``, ``journal`` and ``operations`` exist only after
    ``__enter__``; resolve them inside the with-block, never from a unit
    of work that has exited. Whatever is staged is written together or
    not at all.
    """

    accounts: LedgerAccountRepository
    journal: JournalEntryRepository
    operations: PostingOperationRepository

    def __enter__(self) -> Self: ...

    def __exit__(self, exc_type, exc_val, exc_tb) -> None: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...
