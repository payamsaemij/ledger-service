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

Holds (Issue 10): ``reserved`` is the part of the balance that ACTIVE
reservations keep out of reach. A hold moves no money, so it never touches
the journal or the balance; it only raises ``reserved``. What an account
may still use is its AVAILABLE balance, ``balance - reserved`` — and that,
not the balance, is what every decrease is checked against: held money
cannot be spent by another posting. ``reserved`` is a projection too, of
the account's ACTIVE reservations, and changes only in the same
transaction as the reservation that caused it, under the account's row
lock — so ``balance - reserved`` never falls below the floor.

v1 policies (documented deliberately):
- available balances never go negative: min_balance >= 0 and every
  decrease (a posting, a new hold) is floor-guarded against what is
  available. Overdraft accounts need a signed-money model — deferred.
- balances change ONLY through journal postings (``apply_lines``, driven
  by the posting use case under row locks) or a rebuild from the journal
  (``reproject``); ``reserved`` only through ``reserve``/``unreserve``
  (driven by the reservation use cases under the same locks); never
  directly.
- only ACTIVE accounts accept lines or new holds; closing requires a zero
  balance — money must never strand in a closed account.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import Enum
from typing import Self
from uuid import UUID

from app.domain.ledger.accounts.chart import ChartOfAccounts
from app.domain.ledger.accounts.exceptions import (
    AccountCurrencyMismatchError,
    AccountError,
    FloorBreachError,
    InactiveAccountError,
    InsufficientAvailableBalanceError,
    InvalidAccountTransitionError,
    NonZeroBalanceCloseError,
)
from app.domain.ledger.journal.journal import JournalLine
from app.domain.ledger.journal.projection import net_movement
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.currency import Currency
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money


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
    #: The part of the balance held by ACTIVE reservations (never above it).
    reserved: Money
    min_balance: Money
    status: LedgerAccountStatus = LedgerAccountStatus.ACTIVE
    #: Opaque Account Service bank-account id — a traced value, never a key.
    bank_account_id: UUID | None = None

    def __post_init__(self) -> None:
        if self.balance.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))
        if self.min_balance.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))
        if self.reserved.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))
        if self.reserved.amount > self.balance.amount:
            raise AccountError(
                f"account {str(self.reference)!r} reserves {self.reserved.amount},"
                f" more than its balance of {self.balance.amount}"
            )
        self._require_above_floor(self.balance.amount - self.reserved.amount)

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
            reserved=Money.zero(currency),
            min_balance=min_balance or Money.zero(currency),
            bank_account_id=bank_account_id,
        )

    @property
    def available_balance(self) -> Money:
        """What the account may still use: its balance minus what holds keep."""
        return self.balance.subtract(self.reserved)

    # -- balance movements (journal posting only) ---------------------------

    def apply_lines(self, lines: Iterable[JournalLine]) -> Self:
        """Apply THIS account's lines of one journal entry, netted.

        An entry is atomic, so only the account's net movement matters: a
        debit and a credit on the same account inside one entry never
        produce an intermediate balance. A decrease is checked against the
        AVAILABLE balance: money held by reservations is not the posting's
        to take. Returns the account in its new state; raises without
        changing anything when refused.
        """
        if self.status is not LedgerAccountStatus.ACTIVE:
            raise InactiveAccountError(str(self.reference), self.status.value)
        own_lines = tuple(self._require_own(line) for line in lines)
        net = net_movement(self.normal_balance, own_lines)
        if net == 0:
            return self
        resulting = self.balance.amount + net
        self._require_above_floor(resulting - self.reserved.amount)
        return replace(self, balance=Money(resulting, self.currency))

    def reproject(self, balance: Money, reserved: Money | None = None) -> Self:
        """Set the projections to what their sources say they must be.

        Called by the rebuild use case with the net of the account's lines
        and the sum of its ACTIVE reservations. The same floor applies as to
        a posting: a journal that adds up to an impossible balance is
        reported, never silently projected.
        """
        if balance.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))
        held = self.reserved if reserved is None else reserved
        if held.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))
        self._require_above_floor(balance.amount - held.amount)
        return replace(self, balance=balance, reserved=held)

    # -- holds (reservation use cases only, under the account's row lock) ----

    def reserve(self, amount: Money) -> Self:
        """Hold ``amount`` of the balance so nothing else can use it.

        Raises when the hold would leave the account with less AVAILABLE
        than its floor; nothing changes then.
        """
        if self.status is not LedgerAccountStatus.ACTIVE:
            raise InactiveAccountError(str(self.reference), self.status.value)
        if amount.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))
        if not amount.is_positive():
            raise AccountError("a reservation must hold a positive amount")
        available = self.balance.amount - self.reserved.amount
        if available - amount.amount < self.min_balance.amount:
            raise InsufficientAvailableBalanceError(
                str(self.reference), available, amount.amount, self.min_balance.amount
            )
        return replace(self, reserved=self.reserved.add(amount))

    def unreserve(self, amount: Money) -> Self:
        """Give ``amount`` back: the reservation that held it has ended."""
        if amount.currency is not self.currency:
            raise AccountCurrencyMismatchError(str(self.reference))
        if amount.amount > self.reserved.amount:
            raise AccountError(
                f"account {str(self.reference)!r} holds {self.reserved.amount};"
                f" {amount.amount} cannot be released"
            )
        return replace(self, reserved=self.reserved.subtract(amount))

    def _require_above_floor(self, available: int) -> None:
        if available < self.min_balance.amount:
            raise FloorBreachError(str(self.reference), available, self.min_balance.amount)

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
