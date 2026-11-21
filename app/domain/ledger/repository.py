"""Repository contracts the application layer will depend on (Issue 6+).

Protocols live in the domain (the family pattern); SQLAlchemy
implementations arrive with the persistence layer and never leak back.
"""

from typing import Protocol
from uuid import UUID

from app.domain.ledger.account import LedgerAccount
from app.domain.ledger.account_reference import AccountReference
from app.domain.ledger.journal import JournalEntry
from app.domain.ledger.operation_id import OperationId


class JournalEntryRepository(Protocol):
    def add(self, entry: JournalEntry) -> None: ...

    def get(self, entry_id: UUID) -> JournalEntry | None: ...

    def find_by_operation(self, operation_id: OperationId) -> JournalEntry | None: ...


class LedgerAccountRepository(Protocol):
    def add(self, account: LedgerAccount) -> None: ...

    def get(self, reference: AccountReference) -> LedgerAccount | None: ...
