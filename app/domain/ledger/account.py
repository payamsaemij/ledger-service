"""LedgerAccount — the dynamic financial account aggregate.

One row per financial identity the ledger moves money for: customer
deposit subledger accounts (in-bank numbers) and the pseudo accounts.
Provisioned from Account Service lifecycle events (Issue 12); its status
only ever REACTS to that lifecycle — the ledger never invents account
fate on its own.

How a journal line moves a balance (the rule that matters most here):
``balance`` is the account's OWN quantity — what the customer owns, what
is owed to the rail, how much fee income was earned. A line's effect
follows the account's NORMAL BALANCE, inherited from its control account
in the chart: a line on the normal side increases the balance, a line on
the opposite side decreases it. That is why one DEBIT lowers a customer
deposit (credit-normal) while it would raise a loan receivable
(debit-normal). "Debit means money out" is false.

v1 policies (documented deliberately):
- balances never go negative: min_balance >= 0 and decreases are
  floor-guarded. Overdraft accounts need a signed-money model — deferred.
- balances change ONLY through journal postings (``apply_lines``, driven
  by the posting use case under row locks); never directly.
- only ACTIVE accounts accept lines; closing requires a zero balance —
  money must never strand in a closed account.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import Enum
from typing import Self
from uuid import UUID

from app.domain.ledger.account_reference import AccountReference
from app.domain.ledger.chart import ChartOfAccounts
from app.domain.ledger.currency import Currency
from app.domain.ledger.direction import Direction
from app.domain.ledger.exceptions import (
    AccountCurrencyMismatchError,
    AccountError,
    FloorBreachError,
    InactiveAccountError,
    InvalidAccountTransitionError,
    NonZeroBalanceCloseError,
)
from app.domain.ledger.journal import JournalLine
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
    normal_balance: Direction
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
    def provision(
        cls,
        reference: AccountReference,
        chart: ChartOfAccounts,
        opening_balance: Money,
        *,
        min_balance: Money | None = None,
        bank_account_id: UUID | None = None,
    ) -> Self:
        """Provision an ACTIVE account (birth-active, v1).

        The control account and the normal balance come from the chart in
        the same step, so an account can never carry a normal balance that
        contradicts its control account.
        """
        control = chart.control_for(reference)
        return cls(
            reference=reference,
            control_code=control.code,
            normal_balance=control.classification.normal_balance,
            currency=opening_balance.currency,
            balance=opening_balance,
            min_balance=min_balance or Money.zero(opening_balance.currency),
            bank_account_id=bank_account_id,
        )

    @property
    def available_balance(self) -> Money:
        """v1: identical to balance; reservations arrive in Issue 10."""
        return self.balance

    # -- balance movements (journal posting only) ---------------------------

    def apply_lines(self, lines: Iterable[JournalLine]) -> Self:
        """Apply THIS account's lines of one journal entry, netted.

        An entry is atomic, so only the account's net movement matters: a
        debit and a credit on the same account inside one entry never
        produce an intermediate balance. Returns the account in its new
        state; raises without changing anything when refused.
        """
        if self.status is not LedgerAccountStatus.ACTIVE:
            raise InactiveAccountError(str(self.reference), self.status.value)
        net = 0
        for line in lines:
            if line.account != self.reference:
                raise AccountError(
                    f"line belongs to account {str(line.account)!r},"
                    f" not {str(self.reference)!r}"
                )
            if line.amount.currency is not self.currency:
                raise AccountCurrencyMismatchError(str(self.reference))
            if line.direction is self.normal_balance:
                net += line.amount.amount
            else:
                net -= line.amount.amount
        if net == 0:
            return self
        resulting = self.balance.amount + net
        if resulting < self.min_balance.amount:
            raise FloorBreachError(str(self.reference), resulting, self.min_balance.amount)
        return replace(self, balance=Money(resulting, self.currency))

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
