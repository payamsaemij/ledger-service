"""In-memory ports for use-case unit tests.

Honours the same contracts as the PostgreSQL implementation (Issues 7-10):
one transaction per ``with`` block, every write staged and applied together
at commit, rollback discarding exactly the staged writes, a transaction
seeing its own staged writes when it reads, and operation-id uniqueness
enforced at commit.
"""

from collections import defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.application.ledger.ports import OperationAlreadyRecordedError
from app.application.ledger.post_journal import PostJournalHandler
from app.domain.ledger import (
    AccountReference,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OperationId,
    PostingOperation,
    Reservation,
    ReservationChange,
    StatementKey,
    StatementLine,
    StatementSlice,
    default_chart,
    net_movement,
)
from tests.support.ledger import ALICE, BOB, CASH, FEE, RAIL
from tests.support.world import fund


class InMemoryStore:
    """The durable state shared by every unit of work of one test."""

    def __init__(self) -> None:
        self.accounts: dict[AccountReference, LedgerAccount] = {}
        self.entries: dict[UUID, JournalEntry] = {}
        self.operations: dict[OperationId, PostingOperation] = {}
        self.reservations: dict[UUID, Reservation] = {}
        self.history: list[ReservationChange] = []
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
        #: Reservations written by the OPEN transaction: reads see them, as
        #: they would in PostgreSQL; rollback drops them.
        self._pending_reservations: dict[UUID, Reservation] = {}
        self.reservations = _Reservations(store, self._stage, self._pending_reservations)

    def __enter__(self):
        self.rollback()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.rollback()

    def flush(self) -> None:
        """Nothing to send: writes only become visible once committed."""

    def commit(self) -> None:
        if self._store.before_commit is not None:
            self._store.before_commit()
        for operation in self._staged_operations:
            if operation.operation_id in self._store.operations:
                self.rollback()
                raise OperationAlreadyRecordedError(
                    f"operation {operation.operation_id} is already recorded"
                )
        placed = self._store.reservations
        for reservation in self._pending_reservations.values():
            if reservation.reservation_id in placed:
                continue  # a change to a hold that already exists
            if reservation.operation_id in {hold.operation_id for hold in placed.values()}:
                self.rollback()
                raise OperationAlreadyRecordedError(
                    f"operation {reservation.operation_id} is already recorded"
                )
        for write in self._staged:
            write()
        self.rollback()

    def rollback(self) -> None:
        self._staged.clear()
        self._staged_operations.clear()
        self._pending_reservations.clear()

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

    def journal_balances(self) -> dict[AccountReference, int]:
        # The reference definition in Python: the domain's own rule applied
        # to every line the journal holds for each account.
        lines_of: dict[AccountReference, list[JournalLine]] = defaultdict(list)
        for entry in self._store.entries.values():
            for line in entry.lines:
                lines_of[line.account].append(line)
        return {
            reference: net_movement(account.normal_balance, lines_of.get(reference, ()))
            for reference, account in self._store.accounts.items()
        }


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

    def reversal_of(self, entry_id: UUID) -> JournalEntry | None:
        return next(
            (entry for entry in self._store.entries.values() if entry.reverses_entry_id == entry_id),
            None,
        )

    def open_adjustments_of(self, entry_id: UUID) -> tuple[JournalEntry, ...]:
        reversed_entries = {entry.reverses_entry_id for entry in self._store.entries.values()}
        return tuple(
            entry
            for entry in sorted(self._store.entries.values(), key=lambda entry: (entry.posted_at, entry.entry_id))
            if entry.adjusts_entry_id == entry_id and entry.entry_id not in reversed_entries
        )

    def statement_slice(
        self,
        reference: AccountReference,
        *,
        before: StatementKey | None,
        limit: int,
    ) -> StatementSlice:
        """The reference definition in Python, straight from the contract:
        the account's lines in statement order, and the balance right after
        the first one returned."""
        all_lines = sorted(
            (
                StatementLine(
                    entry_id=entry.entry_id,
                    line_no=number,
                    posted_at=entry.posted_at,
                    operation_id=entry.operation_id,
                    account=reference,
                    direction=line.direction,
                    amount=line.amount,
                    reverses_entry_id=entry.reverses_entry_id,
                )
                for entry in self._store.entries.values()
                for number, line in enumerate(entry.lines, start=1)
                if line.account == reference
            ),
            key=lambda line: line.key,
            reverse=True,  # newest first
        )
        if before is None:
            lines = all_lines
        else:
            lines = [line for line in all_lines if line.key < before]
        page = tuple(lines[:limit])
        account = self._store.accounts[reference]

        def balance_after_entry_of(line: StatementLine) -> int:
            """The reference definition of the repository contract: the stored
            balance minus the movement of every LATER entry."""
            entry_key = (line.posted_at, line.entry_id)
            later = [other for other in all_lines if (other.posted_at, other.entry_id) > entry_key]
            return account.balance.amount - net_movement(account.normal_balance, later)

        return StatementSlice(
            lines=page,
            balance_after={line.entry_id: balance_after_entry_of(line) for line in page},
        )


class _Reservations:
    def __init__(
        self,
        store: InMemoryStore,
        stage: Callable[..., None],
        pending: dict[UUID, Reservation],
    ) -> None:
        self._store = store
        self._stage = stage
        self._pending = pending

    def _visible(self) -> dict[UUID, Reservation]:
        # Committed rows overlaid with this transaction's own writes.
        return {**self._store.reservations, **self._pending}

    def _put(self, reservation: Reservation) -> None:
        self._stage(
            lambda: self._store.reservations.__setitem__(
                reservation.reservation_id, reservation
            )
        )
        self._pending[reservation.reservation_id] = reservation

    def add(self, reservation: Reservation) -> None:
        self._put(reservation)

    def save(self, reservation: Reservation) -> None:
        self._put(reservation)

    def get(self, reservation_id: UUID) -> Reservation | None:
        return self._visible().get(reservation_id)

    def account_of(self, reservation_id: UUID) -> AccountReference | None:
        reservation = self._visible().get(reservation_id)
        return None if reservation is None else reservation.account

    def get_by_operation(self, operation_id: OperationId) -> Reservation | None:
        return next(
            (
                reservation
                for reservation in self._visible().values()
                if reservation.operation_id == operation_id
            ),
            None,
        )

    def due_on(
        self, account: AccountReference, *, now: datetime
    ) -> tuple[Reservation, ...]:
        return tuple(
            reservation
            for _, reservation in sorted(self._visible().items())
            if reservation.account == account
            and reservation.is_active
            and reservation.expires_at <= now
        )

    def accounts_with_due(self, *, now: datetime) -> tuple[AccountReference, ...]:
        return tuple(
            dict.fromkeys(
                reservation.account
                for reservation in self._visible().values()
                if reservation.is_active and reservation.expires_at <= now
            )
        )

    def held_amounts(self) -> dict[AccountReference, int]:
        # The reference definition: the domain's ACTIVE holds, summed.
        totals: dict[AccountReference, int] = defaultdict(int)
        for reservation in self._visible().values():
            if reservation.is_active:
                totals[reservation.account] += reservation.amount.amount
        return dict(totals)

    def record(self, change: ReservationChange) -> None:
        self._stage(lambda: self._store.history.append(change))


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


@dataclass
class World:
    """A provisioned, funded in-memory world for use-case tests."""

    store: InMemoryStore
    handler: PostJournalHandler
    #: Journal entries the funding of this world wrote.
    funding_entries: int

    def posted(self) -> int:
        """Journal entries written by the test's own postings."""
        return len(self.store.entries) - self.funding_entries


def funded_world(balances: dict[AccountReference, int]) -> World:
    """The standard cast of accounts (plus the funded ones), opened at zero
    and funded through the journal."""
    chart = default_chart()
    store = InMemoryStore()
    for reference in (ALICE, BOB, FEE, RAIL, CASH, *balances):
        store.accounts[reference] = LedgerAccount.provision(reference, chart)

    def make_handler() -> PostJournalHandler:
        return PostJournalHandler(InMemoryUnitOfWork(store))

    funding = fund(make_handler, balances)
    return World(store=store, handler=make_handler(), funding_entries=funding)
