"""In-memory ports for use-case unit tests.

Honours the same contracts as the PostgreSQL implementation (Issues 7-12):
one transaction per ``with`` block, every write staged and applied together
at commit, rollback discarding exactly the staged writes, a transaction
seeing its own staged writes when it reads, and the keys the database
keeps unique (operation ids, deferred event ids) refused at commit. The event ports behave the same way: an event the use
case announces, an inbox row it writes and an event it defers are committed
with the change they belong to, or not at all.
"""

from collections import defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from app.application.ledger.events.ports import DeferredAccountEvent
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
    own_accounts,
)
from tests.support.ledger import ALICE, BOB
from tests.support.world import fund


class InMemoryStore:
    """The durable state shared by every unit of work of one test."""

    def __init__(self) -> None:
        self.accounts: dict[AccountReference, LedgerAccount] = {}
        self.entries: dict[UUID, JournalEntry] = {}
        self.operations: dict[OperationId, PostingOperation] = {}
        self.reservations: dict[UUID, Reservation] = {}
        self.history: list[ReservationChange] = []
        #: What the ledger announced, in order: (event type, aggregate id, payload).
        self.outbox: list[tuple[str, UUID, dict]] = []
        #: The inbox: event id -> (handler name, note).
        self.processed: dict[UUID, tuple[str, str | None]] = {}
        self.deferred: dict[UUID, _DeferredEvent] = {}
        #: Runs at the start of every commit: the hook through which tests
        #: simulate a concurrent transaction that wins the race.
        self.before_commit: Callable[[], None] | None = None


@dataclass
class _DeferredEvent:
    event: DeferredAccountEvent
    applied: bool = False
    note: str | None = None


class AlreadyExists(Exception):
    """What the database says when a key that must be unique already has a row."""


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
        #: Event-port writes of the OPEN transaction, visible to its reads.
        self._pending_processed: set[UUID] = set()
        self._pending_deferred: dict[UUID, _DeferredEvent] = {}
        self.events = _Events(store, self._stage)
        self.inbox = _Inbox(store, self._stage, self._pending_processed)
        self.deferred = _DeferredEvents(store, self._stage, self._pending_deferred)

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
        for event_id in self._pending_deferred:
            if event_id in self._store.deferred:  # the deferred table's primary key
                self.rollback()
                raise AlreadyExists(f"deferred account event {event_id} already exists")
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
        self._pending_processed.clear()
        self._pending_deferred.clear()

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

    def add_if_absent(self, account: LedgerAccount) -> bool:
        if account.reference in self._store.accounts:
            return False
        self.add(account)
        return True

    def reference_of_bank_account(self, bank_account_id: UUID) -> AccountReference | None:
        return next(
            (
                account.reference
                for account in self._store.accounts.values()
                if account.bank_account_id == bank_account_id
            ),
            None,
        )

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


class _Events:
    """The outbox: what a use case announces is committed with its change."""

    def __init__(self, store: InMemoryStore, stage: Callable[..., None]) -> None:
        self._store = store
        self._stage = stage

    def record(self, event_type: str, aggregate_id: UUID, payload: dict) -> None:
        self._stage(lambda: self._store.outbox.append((event_type, aggregate_id, dict(payload))))


class _Inbox:
    """The inbox: an event id is remembered in the transaction of its effect."""

    def __init__(
        self,
        store: InMemoryStore,
        stage: Callable[..., None],
        pending: set[UUID],
    ) -> None:
        self._store = store
        self._stage = stage
        self._pending = pending

    def record(
        self, event_id: UUID, *, handler_name: str, note: str | None = None
    ) -> bool:
        if event_id in self._store.processed or event_id in self._pending:
            return False
        self._pending.add(event_id)
        self._stage(lambda: self._remember(event_id, handler_name, note))
        return True

    def _remember(self, event_id: UUID, handler_name: str, note: str | None) -> None:
        self._store.processed[event_id] = (handler_name, note)
        self._pending.discard(event_id)


class _DeferredEvents:
    """Status events waiting for their account; applied at most once."""

    def __init__(
        self,
        store: InMemoryStore,
        stage: Callable[..., None],
        pending: dict[UUID, _DeferredEvent],
    ) -> None:
        self._store = store
        self._stage = stage
        self._pending = pending

    def add(
        self,
        event_id: UUID,
        *,
        account_id: UUID,
        occurred_at: datetime,
        payload: dict,
    ) -> None:
        self._pending[event_id] = _DeferredEvent(
            event=DeferredAccountEvent(
                event_id=event_id,
                account_id=account_id,
                occurred_at=occurred_at,
                payload=dict(payload),
                received_at=datetime.now(UTC),
            )
        )
        self._stage(lambda: self._store.deferred.__setitem__(event_id, self._pending.pop(event_id)))

    def waiting_for(self, account_id: UUID) -> tuple[DeferredAccountEvent, ...]:
        # Committed events overlaid with this transaction's own writes.
        visible = {**self._store.deferred, **self._pending}
        return tuple(
            holder.event
            for holder in sorted(
                visible.values(),
                key=lambda holder: (holder.event.occurred_at, holder.event.event_id),
            )
            if holder.event.account_id == account_id and not holder.applied
        )

    def mark_applied(self, event_id: UUID, *, note: str | None = None) -> None:
        self._stage(lambda: self._apply(event_id, note))

    def _apply(self, event_id: UUID, note: str | None) -> None:
        holder = self._store.deferred[event_id]
        holder.applied = True
        holder.note = note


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
    for reference in (ALICE, BOB, *own_accounts(), *balances):
        store.accounts[reference] = LedgerAccount.provision(reference, chart)

    def make_handler() -> PostJournalHandler:
        return PostJournalHandler(InMemoryUnitOfWork(store))

    funding = fund(make_handler, balances)
    return World(store=store, handler=make_handler(), funding_entries=funding)
