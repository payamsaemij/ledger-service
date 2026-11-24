"""The repository contract of the ledger account.

Protocols live in the domain (the family pattern); the SQLAlchemy
implementation is in the persistence layer and never leaks back.
"""

from collections.abc import Collection
from typing import Protocol

from app.domain.ledger.accounts.account import LedgerAccount
from app.domain.ledger.value_objects.account_reference import AccountReference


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
