"""Repository contracts the application layer depends on (Issue 6+).

Protocols live in the domain (the family pattern); SQLAlchemy
implementations arrive with the persistence layer and never leak back.
"""

from collections.abc import Collection
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.domain.ledger.accounts.account import LedgerAccount
from app.domain.ledger.journal.journal import JournalEntry
from app.domain.ledger.journal.posting_operation import PostingOperation
from app.domain.ledger.journal.statement import StatementKey, StatementSlice
from app.domain.ledger.reservations.reservation import Reservation, ReservationChange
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


class ReservationRepository(Protocol):
    def add(self, reservation: Reservation) -> None: ...

    def get(self, reservation_id: UUID) -> Reservation | None: ...

    def account_of(self, reservation_id: UUID) -> AccountReference | None:
        """Which account the reservation holds funds on (``None`` if there is
        no such reservation). For use BEFORE that account's row is locked:
        it reads one column, so ``get`` after the lock is a real read of the
        committed row and not a copy cached from before the lock."""
        ...

    def get_by_operation(self, operation_id: OperationId) -> Reservation | None: ...

    def save(self, reservation: Reservation) -> None:
        """Write a changed reservation onto its row (the caller holds the
        account's row lock, so every change to one account's holds is
        serialised)."""
        ...

    def due_on(self, account: AccountReference, *, now: datetime) -> tuple[Reservation, ...]:
        """The account's ACTIVE reservations whose ``expires_at`` has passed
        (``expires_at <= now``), in a stable order. The caller must hold the
        account's row lock: an expired hold is ended by a transaction, and
        until then it still reserves its funds."""
        ...

    def accounts_with_due(self, *, now: datetime) -> tuple[AccountReference, ...]:
        """The accounts that have at least one ACTIVE reservation whose
        ``expires_at`` has passed."""
        ...

    def held_amounts(self) -> dict[AccountReference, int]:
        """Every account's reserved amount as the reservations alone say it
        must be: the sum of its ACTIVE reservations' amounts (absent for an
        account without holds). The reference the stored ``reserved``
        projection is checked against and rebuilt from."""
        ...

    def record(self, change: ReservationChange) -> None: ...
