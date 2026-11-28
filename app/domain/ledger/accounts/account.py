"""LedgerAccount — the dynamic financial account aggregate.

One row per financial identity the ledger moves money for: customer
deposit subledger accounts (in-bank numbers) and the ledger's own
accounts (cash, loans, settlements in transit, fee income, interest
income) — see ``app.domain.ledger.journal.booking`` for who may move them.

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

The lifecycle (Issue 12) belongs to Account Service, which owns the bank
account: its status there is carried to the ledger account unchanged, and
the ledger never changes an account's fate on its own. What the ledger
adds is what each status allows HERE, where the money is:

- ACTIVE takes everything: lines either way, and new holds.
- FROZEN still takes money in (a refund may arrive) but pays nothing out
  and takes no new hold.
- PENDING_ACTIVATION and BLOCKED take nothing.
- CLOSED takes nothing and is final. An account closes only with nothing
  left in it, so money can never strand in a closed account.
- CLOSING is the ledger's own status: Account Service has closed the bank
  account while funds were still here. Money may then only go OUT, and
  the posting that empties the account makes it CLOSED.

v1 policies (documented deliberately):
- available balances never go negative: min_balance >= 0 and every
  decrease (a posting, a new hold) is floor-guarded against what is
  available. Overdraft accounts need a signed-money model — deferred.
- balances change ONLY through journal postings (``apply_lines``, driven
  by the posting use case under row locks) or a rebuild from the journal
  (``reproject``); ``reserved`` only through ``reserve``/``unreserve``
  (driven by the reservation use cases under the same locks); never
  directly.
- only ACTIVE accounts take a new hold.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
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
    StaleAccountStatusError,
)
from app.domain.ledger.journal.journal import JournalLine
from app.domain.ledger.journal.projection import net_movement
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.currency import Currency
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money


class LedgerAccountStatus(str, Enum):
    """An account's status: Account Service's own, plus one of the ledger's.

    The first five are the bank account's status at Account Service, kept
    exactly as its lifecycle events report it. ``CLOSING`` is the ledger's
    own: the bank account is closed there but still holds funds here.
    """

    PENDING_ACTIVATION = "PENDING_ACTIVATION"
    ACTIVE = "ACTIVE"
    FROZEN = "FROZEN"
    BLOCKED = "BLOCKED"
    CLOSED = "CLOSED"
    CLOSING = "CLOSING"


#: The statuses Account Service reports for a bank account. ``CLOSING`` is
#: not among them: the ledger sets it itself (see ``status_changed``).
BANK_ACCOUNT_STATUSES = frozenset(
    {
        LedgerAccountStatus.PENDING_ACTIVATION,
        LedgerAccountStatus.ACTIVE,
        LedgerAccountStatus.FROZEN,
        LedgerAccountStatus.BLOCKED,
        LedgerAccountStatus.CLOSED,
    }
)

#: Once the bank account is closed at Account Service, its ledger account can
#: only finish closing: nothing reported afterwards moves it.
_FINAL_STATUSES = frozenset({LedgerAccountStatus.CLOSED, LedgerAccountStatus.CLOSING})

#: What an account in each status still takes: (money coming in, money going
#: out). "In" raises the balance and "out" lowers it, whatever the account's
#: normal side. Holds are separate: only an ACTIVE account takes a new one.
_ACCEPTS: dict[LedgerAccountStatus, tuple[bool, bool]] = {
    LedgerAccountStatus.PENDING_ACTIVATION: (False, False),
    LedgerAccountStatus.ACTIVE: (True, True),
    LedgerAccountStatus.FROZEN: (True, False),
    LedgerAccountStatus.BLOCKED: (False, False),
    LedgerAccountStatus.CLOSED: (False, False),
    LedgerAccountStatus.CLOSING: (False, True),
}


@dataclass(frozen=True, slots=True)
class LedgerAccount:
    """A financial account with a guarded balance, whose lifecycle is Account Service's."""

    reference: AccountReference
    control_code: str
    normal_balance: Direction
    currency: Currency
    balance: Money
    #: The part of the balance held by ACTIVE reservations (never above it).
    reserved: Money
    min_balance: Money
    #: ACTIVE for one of the ledger's own accounts; otherwise the bank
    #: account's status at Account Service.
    status: LedgerAccountStatus = LedgerAccountStatus.ACTIVE
    #: Opaque Account Service bank-account id — a traced value, never a key.
    bank_account_id: UUID | None = None
    #: When Account Service last set the status: the moment the event that
    #: set it happened. ``None`` until a lifecycle event has moved the account.
    status_changed_at: datetime | None = None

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
        status: LedgerAccountStatus = LedgerAccountStatus.ACTIVE,
        status_changed_at: datetime | None = None,
    ) -> Self:
        """Provision an account that opens at ZERO.

        Money reaches an account only through a journal entry, which is
        what keeps every balance rebuildable from the journal. The control
        account and the normal balance come from the chart in the same
        step, so an account can never carry a normal balance that
        contradicts its control account.

        One of the ledger's own accounts (cash, loans, the fee and interest
        income, ...) is ACTIVE from the start. A bank account is born
        PENDING_ACTIVATION, as Account Service opened it, and its later
        statuses arrive as that service's events; nothing else can be
        provisioned.
        """
        if status not in (LedgerAccountStatus.PENDING_ACTIVATION, LedgerAccountStatus.ACTIVE):
            raise AccountError(f"account {str(reference)!r} cannot open as {status.value}")
        control = chart.control_for(reference)
        return cls(
            reference=reference,
            control_code=control.code,
            normal_balance=control.classification.normal_balance,
            currency=currency,
            balance=Money.zero(currency),
            reserved=Money.zero(currency),
            min_balance=min_balance or Money.zero(currency),
            status=status,
            bank_account_id=bank_account_id,
            status_changed_at=status_changed_at,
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
        to take. What the account may still take follows its status (see
        the module). Returns the account in its new state; raises without
        changing anything when refused.
        """
        own_lines = tuple(self._require_own(line) for line in lines)
        net = net_movement(self.normal_balance, own_lines)
        self._require_accepts(net)
        if net == 0:
            return self
        resulting = self.balance.amount + net
        self._require_above_floor(resulting - self.reserved.amount)
        return replace(
            self,
            balance=Money(resulting, self.currency),
            status=self._status_once_at(resulting),
        )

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
        return replace(
            self, balance=balance, reserved=held, status=self._status_once_at(balance.amount)
        )

    # -- holds (reservation use cases only, under the account's row lock) ----

    def reserve(self, amount: Money) -> Self:
        """Hold ``amount`` of the balance so nothing else can use it.

        Raises when the hold would leave the account with less AVAILABLE
        than its floor; nothing changes then. Only an ACTIVE account takes
        a new hold: the money of a frozen, blocked or closing account must
        stay free to go where Account Service says it may.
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

    def _require_accepts(self, net: int) -> None:
        """The status decides whether money may move through the account this way."""
        takes_in, gives_out = _ACCEPTS[self.status]
        if net > 0:
            accepted = takes_in
        elif net < 0:
            accepted = gives_out
        else:
            accepted = takes_in or gives_out  # nothing moves: the account must still be usable
        if not accepted:
            raise InactiveAccountError(str(self.reference), self.status.value)

    def _status_once_at(self, resulting_balance: int) -> LedgerAccountStatus:
        """An account that is closing is closed by the move that leaves nothing in it."""
        if self.status is LedgerAccountStatus.CLOSING and resulting_balance == 0:
            return LedgerAccountStatus.CLOSED
        return self.status

    # -- lifecycle (Account Service's events drive this) ----------------------

    def status_changed(self, new: LedgerAccountStatus, *, changed_at: datetime) -> Self:
        """The account once Account Service reports its status is now ``new``.

        ``changed_at`` is the moment the change happened at Account Service.
        A change dated before the one the account already carries is stale
        — an event redelivered out of order — and is refused: the ledger
        never moves an account back to a status it has left. A change dated
        after a gap is applied as it stands: Account Service owns the
        lifecycle, and its latest word is the truth.

        Closing is the one status the ledger adapts to its own rule. An
        account closes only with nothing left in it, so money can never
        strand in a closed account: when Account Service closes a bank
        account that still holds funds here, the ledger account becomes
        CLOSING instead — money may go out, nothing comes in — and the
        posting that empties it makes it CLOSED. Once the bank account is
        closed there, nothing reopens it here.
        """
        if self.status_changed_at is not None and changed_at < self.status_changed_at:
            raise StaleAccountStatusError(str(self.reference), self.status.value, new.value)
        if self.status in _FINAL_STATUSES or new not in BANK_ACCOUNT_STATUSES:
            # CLOSED and CLOSING are final here, and CLOSING is never reported.
            raise InvalidAccountTransitionError(self.status.value, new.value)
        if new is LedgerAccountStatus.CLOSED and not self.balance.is_zero():
            return replace(self, status=LedgerAccountStatus.CLOSING, status_changed_at=changed_at)
        return replace(self, status=new, status_changed_at=changed_at)
