"""The repository contracts of the journal: its entries and posting operations.

Protocols live in the domain (the family pattern); the SQLAlchemy
implementations are in the persistence layer and never leak back.
"""

from typing import Protocol
from uuid import UUID

from app.domain.ledger.journal.journal import JournalEntry
from app.domain.ledger.journal.posting_operation import PostingOperation
from app.domain.ledger.journal.statement import StatementKey, StatementSlice
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.operation_id import OperationId


class JournalEntryRepository(Protocol):
    def add(self, entry: JournalEntry) -> None: ...

    def get(self, entry_id: UUID) -> JournalEntry | None: ...

    def find_by_operation(self, operation_id: OperationId) -> JournalEntry | None: ...

    def statement_slice(
        self,
        reference: AccountReference,
        *,
        before: StatementKey | None,
        limit: int,
    ) -> StatementSlice:
        """One page of an account's statement, newest first.

        Returns the account's lines that are strictly older than ``before``
        (every line when ``before`` is None), in statement order, at most
        ``limit`` of them — together with the balance each entry on the
        page left behind (after its whole movement). The lines and the
        balances MUST come from a single consistent read: a page may never
        mix state from before and after a posting.
        """
        ...


class PostingOperationRepository(Protocol):
    def get(self, operation_id: OperationId) -> PostingOperation | None: ...

    def add(self, operation: PostingOperation) -> None: ...
