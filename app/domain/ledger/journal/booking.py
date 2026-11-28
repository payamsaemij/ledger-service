"""Booking the bank's business: the journal lines each operation is made of.

Transfer Service and Lending Service ask the ledger to post what happened —
a transfer, a loan paid out, a loan paid back. They say what and how much;
which accounts the entry moves is the ledger's own accounting rule, decided
here and never sent by a caller:

- ``TransferPosting`` moves money between two customers' accounts. The
  source pays the amount and the fee; the destination receives the amount;
  the fee is the bank's income.
- ``ExternalTransferPosting`` sends money out through a payment rail. The
  source pays the amount and the fee; the amount waits in transit until the
  rail settles it, and the fee is the bank's income.
- ``LoanDisbursementPosting`` turns a loan into a customer's balance: the
  bank's loans grow, and the customer's account receives the amount.
- ``LoanRepaymentPosting`` pays a loan back out of a customer's balance: the
  customer pays the amount, the loans shrink by its principal, and the part
  that is interest is the bank's income.

Each object is one operation described by its money; ``lines`` is the entry
it is booked as. All the legs go into that one entry, so they post together
or not at all. Where an operation names a customer's account it must be
one: the ledger's own accounts are touched only by the operations that own
them.
"""

from dataclasses import dataclass

from app.domain.ledger.journal.exceptions import (
    BookingError,
    InterestExceedsPaymentError,
    NotACustomerAccountError,
    SameAccountTransferError,
)
from app.domain.ledger.journal.journal import JournalLine, PostingKind
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.currency import Currency
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money


def _require_a_customer(reference: AccountReference) -> None:
    if reference.is_pseudo():
        raise NotACustomerAccountError(str(reference))


def _require_same_currency(amount: Money, other: Money, what: str) -> None:
    if other.currency is not amount.currency:
        raise BookingError(
            f"{what} must be in the currency of the amount ({amount.currency.value}),"
            f" not {other.currency.value}"
        )


def _paid_by_the_source(
    source: AccountReference, beneficiary: AccountReference, amount: Money, fee: Money
) -> tuple[JournalLine, ...]:
    """``source`` pays ``amount`` and ``fee``; ``beneficiary`` receives ``amount``.

    A fee of zero has no leg: an entry has no use for a line that moves
    nothing.
    """
    lines = [
        JournalLine(source, Direction.DEBIT, amount.add(fee)),
        JournalLine(beneficiary, Direction.CREDIT, amount),
    ]
    if fee.is_positive():
        lines.append(JournalLine(AccountReference.fee_income(), Direction.CREDIT, fee))
    return tuple(lines)


@dataclass(frozen=True, slots=True)
class TransferPosting:
    """Money moves between two customers' accounts; the bank keeps the fee."""

    source: AccountReference
    destination: AccountReference
    amount: Money
    fee: Money

    def __post_init__(self) -> None:
        _require_a_customer(self.source)
        _require_a_customer(self.destination)
        if self.source == self.destination:
            raise SameAccountTransferError(str(self.source))
        _require_same_currency(self.amount, self.fee, "a transfer's fee")

    @property
    def kind(self) -> PostingKind:
        return PostingKind.TRANSFER

    def lines(self) -> tuple[JournalLine, ...]:
        return _paid_by_the_source(self.source, self.destination, self.amount, self.fee)


@dataclass(frozen=True, slots=True)
class ExternalTransferPosting:
    """Money leaves the bank through a payment rail; the bank keeps the fee.

    The amount is owed to the rail from here on: it waits in transit until
    the rail settles it.
    """

    source: AccountReference
    amount: Money
    fee: Money

    def __post_init__(self) -> None:
        _require_a_customer(self.source)
        _require_same_currency(self.amount, self.fee, "an external transfer's fee")

    @property
    def kind(self) -> PostingKind:
        return PostingKind.EXTERNAL_TRANSFER

    def lines(self) -> tuple[JournalLine, ...]:
        return _paid_by_the_source(
            self.source, AccountReference.external_settlement(), self.amount, self.fee
        )


@dataclass(frozen=True, slots=True)
class LoanDisbursementPosting:
    """A loan is paid out: the bank's loans grow, the borrower's balance with them."""

    account: AccountReference
    amount: Money

    def __post_init__(self) -> None:
        _require_a_customer(self.account)

    @property
    def kind(self) -> PostingKind:
        return PostingKind.LOAN_DISBURSEMENT

    def lines(self) -> tuple[JournalLine, ...]:
        return (
            JournalLine(AccountReference.loans(), Direction.DEBIT, self.amount),
            JournalLine(self.account, Direction.CREDIT, self.amount),
        )


@dataclass(frozen=True, slots=True)
class LoanRepaymentPosting:
    """A loan is paid back out of the borrower's balance, interest included.

    ``interest`` is the part of ``amount`` that pays for the loan rather than
    off it: it is the bank's income. The rest pays the loan down.
    """

    account: AccountReference
    amount: Money
    interest: Money = Money.zero(Currency.IRR)

    def __post_init__(self) -> None:
        _require_a_customer(self.account)
        _require_same_currency(self.amount, self.interest, "a repayment's interest")
        if self.interest.amount > self.amount.amount:
            raise InterestExceedsPaymentError(self.interest.amount, self.amount.amount)

    @property
    def kind(self) -> PostingKind:
        return PostingKind.LOAN_REPAYMENT

    def lines(self) -> tuple[JournalLine, ...]:
        lines = [JournalLine(self.account, Direction.DEBIT, self.amount)]
        principal = self.amount.subtract(self.interest)
        if principal.is_positive():
            lines.append(JournalLine(AccountReference.loans(), Direction.CREDIT, principal))
        if self.interest.is_positive():
            lines.append(
                JournalLine(AccountReference.interest_income(), Direction.CREDIT, self.interest)
            )
        return tuple(lines)


#: Any of the bank's operations another service asks the ledger to post.
Posting = TransferPosting | ExternalTransferPosting | LoanDisbursementPosting | LoanRepaymentPosting
