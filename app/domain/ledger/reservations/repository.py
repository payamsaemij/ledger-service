"""The repository contract of the reservation.

Protocols live in the domain (the family pattern); the SQLAlchemy
implementation is in the persistence layer and never leaks back.
"""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.domain.ledger.reservations.reservation import Reservation, ReservationChange
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.operation_id import OperationId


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
