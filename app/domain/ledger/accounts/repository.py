"""The repository contract of the ledger account.

Protocols live in the domain (the family pattern); the SQLAlchemy
implementation is in the persistence layer and never leaks back.
"""

from collections.abc import Collection
from typing import Protocol
from uuid import UUID

from app.domain.ledger.accounts.account import LedgerAccount
from app.domain.ledger.value_objects.account_reference import AccountReference


class LedgerAccountRepository(Protocol):
    def add(self, account: LedgerAccount) -> None: ...

    def add_if_absent(self, account: LedgerAccount) -> bool:
        """Provision ``account`` unless its reference is provisioned already.

        ``True`` when this call created it. Two callers provisioning the same
        account at once cannot both create it, and neither of them fails.
        """
        ...

    def get(self, reference: AccountReference) -> LedgerAccount | None: ...

    def reference_of_bank_account(self, bank_account_id: UUID) -> AccountReference | None:
        """Which ledger account belongs to a bank account (``None`` when none does).

        Account Service names an account by its id there, and so do its
        events: this is how the ledger learns which of its accounts an
        event talks about. It is a light read — nothing is locked and the
        account is not loaded. A use case that means to change the account
        loads it again with ``get_locked``.
        """
        ...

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
