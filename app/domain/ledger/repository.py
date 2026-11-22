"""Repository contracts the application layer depends on (Issue 6+).

Protocols live in the domain (the family pattern); SQLAlchemy
implementations arrive with the persistence layer and never leak back.
"""

from collections.abc import Collection
from typing import Protocol
from uuid import UUID

from app.domain.ledger.account import LedgerAccount
from app.domain.ledger.account_reference import AccountReference
from app.domain.ledger.journal import JournalEntry
from app.domain.ledger.operation_id import OperationId
from app.domain.ledger.posting_operation import PostingOperation


class JournalEntryRepository(Protocol):
    def add(self, entry: JournalEntry) -> None: ...

    def get(self, entry_id: UUID) -> JournalEntry | None: ...

    def find_by_operation(self, operation_id: OperationId) -> JournalEntry | None: ...


class LedgerAccountRepository(Protocol):
    def add(self, account: LedgerAccount) -> None: ...

    def get(self, reference: AccountReference) -> LedgerAccount | None: ...

    def get_locked(
        self, references: Collection[AccountReference]
    ) -> dict[AccountReference, LedgerAccount]:
        """The accounts for ``references`` with their rows locked until the
        unit of work ends, acquired in a deterministic order (deadlock-free).
        References without an account are simply absent from the result.
        """
        ...

    def save(self, account: LedgerAccount) -> None:
        """Write a changed account onto the row this unit of work loaded.

        The account must have come back from ``get``/``get_locked`` (or been
        added) through the same unit of work, so the write carries the state
        that unit of work actually saw.
        """
        ...

    def journal_balances(self) -> dict[AccountReference, int]:
        """Every provisioned account's balance as the journal alone says it
        must be: the net of its lines (zero for an account without lines).
        This is the reference the stored projection is checked against and
        rebuilt from — the SQL mirror of the domain's ``net_movement``.
        """
        ...


class PostingOperationRepository(Protocol):
    def get(self, operation_id: OperationId) -> PostingOperation | None: ...

    def add(self, operation: PostingOperation) -> None: ...
