"""LedgerAccount — the dynamic financial account aggregate.

One row per financial identity the ledger moves money for: customer
deposit subledger accounts (in-bank numbers) and the pseudo accounts.
Provisioned from Account Service lifecycle events (Issue 12); its status
only ever REACTS to that lifecycle — the ledger never invents account
fate on its own.

v1 policies (documented deliberately):
- balances never go negative: min_balance >= 0 and debits are floor-
  guarded. Overdraft accounts need a signed-money model — deferred.
- balances change ONLY through journal postings (the projection updater
  of Issue 8 calls debit/credit under row locks); never directly.
- closing requires a zero balance — money must never strand in a
  closed account.
"""

from dataclasses import dataclass, replace
from enum import Enum
from typing import Self
from uuid import UUID

from app.domain.ledger.account_reference import AccountReference
from app.domain.ledger.currency import Currency
from app.domain.ledger.exceptions import (
    AccountCurrencyMismatchError,
    FloorBreachError,
    InactiveAccountError,
    InvalidAccountTransitionError,
    NonZeroBalanceCloseError,
)
from app.domain.ledger.money import Money


class LedgerAccountStatus(str, Enum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    CLOSED = "CLOSED"


#: Allowed status transitions; CLOSED is terminal.
_TRANSITIONS: dict[LedgerAccountStatus, frozenset[LedgerAccountStatus]] = {
    LedgerAccountStatus.ACTIVE: frozenset(
        {LedgerAccountStatus.SUSPENDED, LedgerAccountStatus.CLOSED}
    ),
    LedgerAccountStatus.SUSPENDED: frozenset(
        {LedgerAccountStatus.ACTIVE, LedgerAccountStatus.CLOSED}
    ),
    LedgerAccountStatus.CLOSED: frozenset(),
}


@dataclass(frozen=True, slots=True)
class LedgerAccount:
    """A financial account with a guarded balance and a reactive lifecycle."""

    reference: AccountReference
    control_code: str
    currency: Currency
    balance: Money
    min_balance: Money
    status: LedgerAccountStatus = LedgerAccountStatus.ACTIVE
    #: Opaque Account Service bank-account id — a traced value, never a key.
    bank_account_id: UUID | None = None

    def __post_init__(self) -> None:
        if self.balance.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))
        if self.min_balance.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))
        if self.balance.amount < self.min_balance.amount:
            raise FloorBreachError(
                str(self.reference), self.balance.amount, self.min_balance.amount
            )

    @classmethod
    def open(
        cls,
        reference: AccountReference,
        control_code: str,
        opening_balance: Money,
        *,
        min_balance: Money | None = None,
        bank_account_id: UUID | None = None,
    ) -> Self:
        """Provision an ACTIVE account (birth-active, v1)."""
        floor = min_balance or Money.zero(opening_balance.currency)
        return cls(
            reference=reference,
            control_code=control_code,
            currency=opening_balance.currency,
            balance=opening_balance,
            min_balance=floor,
            bank_account_id=bank_account_id,
        )

    @property
    def available_balance(self) -> Money:
        """v1: identical to balance; reservations arrive in Issue 10."""
        return self.balance

    # -- balance movements (journal projection updater only) ----------------

    def debit(self, amount: Money) -> Self:
        self._require_postable(amount)
        resulting = self.balance.amount - amount.amount
        if resulting < self.min_balance.amount:
            raise FloorBreachError(
                str(self.reference), resulting, self.min_balance.amount
            )
        return replace(self, balance=Money(resulting, self.currency))

    def credit(self, amount: Money) -> Self:
        self._require_postable(amount)
        resulting = self.balance.amount + amount.amount
        return replace(self, balance=Money(resulting, self.currency))

    def _require_postable(self, amount: Money) -> None:
        if self.status is not LedgerAccountStatus.ACTIVE:
            raise InactiveAccountError(str(self.reference), self.status.value)
        if amount.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))

    # -- reactive lifecycle (Account Service events drive these) ------------

    def suspend(self) -> Self:
        return self._transition(LedgerAccountStatus.SUSPENDED)

    def reactivate(self) -> Self:
        return self._transition(LedgerAccountStatus.ACTIVE)

    def close(self) -> Self:
        if not self.balance.is_zero():
            raise NonZeroBalanceCloseError(str(self.reference), self.balance.amount)
        return self._transition(LedgerAccountStatus.CLOSED)

    def _transition(self, target: LedgerAccountStatus) -> Self:
        if target not in _TRANSITIONS[self.status]:
            raise InvalidAccountTransitionError(self.status.value, target.value)
        return replace(self, status=target)
