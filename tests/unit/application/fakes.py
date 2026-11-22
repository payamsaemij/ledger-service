"""In-memory ports for use-case unit tests.

Honours the same contracts the PostgreSQL implementation will (Issues 7
and 8): one transaction per ``with`` block, every write staged and
applied together at commit, rollback discarding exactly the staged
writes, and operation-id uniqueness enforced at commit.
"""

from collections.abc import Callable, Collection
from uuid import UUID

from app.application.ledger.ports import OperationAlreadyRecordedError
from app.domain.ledger import (
    AccountReference,
    JournalEntry,
    LedgerAccount,
    OperationId,
    PostingOperation,
)


class InMemoryStore:
    """The durable state shared by every unit of work of one test."""

    def __init__(self) -> None:
        self.accounts: dict[AccountReference, LedgerAccount] = {}
        self.entries: dict[UUID, JournalEntry] = {}
        self.operations: dict[OperationId, PostingOperation] = {}
        #: Runs at the start of every commit: the hook through which tests
        #: simulate a concurrent transaction that wins the race.
        self.before_commit: Callable[[], None] | None = None


class InMemoryUnitOfWork:
    """Stages every write and applies it only on commit."""

    def __init__(self, store: InMemoryStore) -> None:
        self._store = store
        self._staged: list[Callable[[], None]] = []
        self._staged_operations: list[PostingOperation] = []
        self.accounts = _Accounts(store, self._stage)
        self.journal = _Journal(store, self._stage)
        self.operations = _Operations(store, self._stage)

    def __enter__(self):
        self.rollback()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.rollback()

    def commit(self) -> None:
        if self._store.before_commit is not None:
            self._store.before_commit()
        for operation in self._staged_operations:
            if operation.operation_id in self._store.operations:
                self.rollback()
                raise OperationAlreadyRecordedError(
                    f"operation {operation.operation_id} is already recorded"
                )
        for write in self._staged:
            write()
        self.rollback()

    def rollback(self) -> None:
        self._staged.clear()
        self._staged_operations.clear()

    def _stage(
        self, write: Callable[[], None], operation: PostingOperation | None = None
    ) -> None:
        self._staged.append(write)
        if operation is not None:
            self._staged_operations.append(operation)


class _Accounts:
    def __init__(self, store: InMemoryStore, stage: Callable[..., None]) -> None:
        self._store = store
        self._stage = stage

    def add(self, account: LedgerAccount) -> None:
        self._stage(lambda: self._store.accounts.__setitem__(account.reference, account))

    def get(self, reference: AccountReference) -> LedgerAccount | None:
        return self._store.accounts.get(reference)

    def get_locked(
        self, references: Collection[AccountReference]
    ) -> dict[AccountReference, LedgerAccount]:
        return {
            reference: self._store.accounts[reference]
            for reference in references
            if reference in self._store.accounts
        }

    def save(self, account: LedgerAccount) -> None:
        self.add(account)


class _Journal:
    def __init__(self, store: InMemoryStore, stage: Callable[..., None]) -> None:
        self._store = store
        self._stage = stage

    def add(self, entry: JournalEntry) -> None:
        self._stage(lambda: self._store.entries.__setitem__(entry.entry_id, entry))

    def get(self, entry_id: UUID) -> JournalEntry | None:
        return self._store.entries.get(entry_id)

    def find_by_operation(self, operation_id: OperationId) -> JournalEntry | None:
        for entry in self._store.entries.values():
            if entry.operation_id == operation_id:
                return entry
        return None


class _Operations:
    def __init__(self, store: InMemoryStore, stage: Callable[..., None]) -> None:
        self._store = store
        self._stage = stage

    def get(self, operation_id: OperationId) -> PostingOperation | None:
        return self._store.operations.get(operation_id)

    def add(self, operation: PostingOperation) -> None:
        self._stage(
            lambda: self._store.operations.__setitem__(operation.operation_id, operation),
            operation,
        )
