"""LedgerAccount — the dynamic financial account aggregate.

One row per financial identity the ledger moves money for: customer
deposit subledger accounts (in-bank numbers) and the ledger's own
accounts (cash, fee income, external settlements in transit). Provisioned
from Account Service lifecycle events (Issue 12); its status only ever
REACTS to that lifecycle — the ledger never invents account fate on its
own.

How a journal line moves a balance (the rule that matters most here):
``balance`` is the account's OWN quantity — what the customer owns, what
is owed to the rail, how much cash the bank holds. A line's effect
follows the account's NORMAL BALANCE, inherited from its control account
in the chart: a line on the normal side increases the balance, a line on
the opposite side decreases it. That is why one DEBIT lowers a customer
deposit (credit-normal) while it raises the bank's cash (debit-normal).
"Debit means money out" is false.

The balance is a PROJECTION of the journal, never a second source of
truth: an account always opens at zero, money can only arrive through a
journal entry, and every balance is therefore the net of the account's
lines — rebuildable at any time (Issue 8).

v1 policies (documented deliberately):
- balances never go negative: min_balance >= 0 and decreases are
  floor-guarded. Overdraft accounts need a signed-money model — deferred.
- balances change ONLY through journal postings (``apply_lines``, driven
  by the posting use case under row locks) or a rebuild from the journal
  (``reproject``); never directly.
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
from app.domain.ledger.projection import net_movement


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
        currency: Currency = Currency.IRR,
        *,
        min_balance: Money | None = None,
        bank_account_id: UUID | None = None,
    ) -> Self:
        """Provision an ACTIVE account that opens at ZERO.

        Money reaches an account only through a journal entry, which is
        what keeps every balance rebuildable from the journal. The control
        account and the normal balance come from the chart in the same
        step, so an account can never carry a normal balance that
        contradicts its control account.
        """
        control = chart.control_for(reference)
        return cls(
            reference=reference,
            control_code=control.code,
            normal_balance=control.classification.normal_balance,
            currency=currency,
            balance=Money.zero(currency),
            min_balance=min_balance or Money.zero(currency),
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
        own_lines = tuple(self._require_own(line) for line in lines)
        net = net_movement(self.normal_balance, own_lines)
        if net == 0:
            return self
        resulting = self.balance.amount + net
        if resulting < self.min_balance.amount:
            raise FloorBreachError(str(self.reference), resulting, self.min_balance.amount)
        return replace(self, balance=Money(resulting, self.currency))

    def reproject(self, balance: Money) -> Self:
        """Set the balance to what the journal says it must be (rebuild only).

        Called by the rebuild use case with the net of the account's lines.
        The same floor applies as to a posting: a journal that adds up to
        an impossible balance is reported, never silently projected.
        """
        if balance.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))
        if balance.amount < self.min_balance.amount:
            raise FloorBreachError(str(self.reference), balance.amount, self.min_balance.amount)
        return replace(self, balance=balance)

    def _require_own(self, line: JournalLine) -> JournalLine:
        if line.account != self.reference:
            raise AccountError(
                f"line belongs to account {str(line.account)!r},"
                f" not {str(self.reference)!r}"
            )
        if line.amount.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))
        return line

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
