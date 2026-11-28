"""The errors of the journal's rules, and the root of the domain's errors.

``JournalError`` is the base of every error the domain raises: the account,
chart and reservation errors inherit from it too (each topic has its own
``exceptions`` module), so one ``except JournalError`` catches every rule the
ledger enforces. All inherit ValueError-family: constructing an invalid
journal entry is a caller input problem, not an infrastructure failure.
"""

from app.domain.ledger.value_objects.currency import Currency
from app.domain.ledger.value_objects.money import Money


class JournalError(ValueError):
    """Base class of journal-construction rule violations."""


class TooFewLinesError(JournalError):
    def __init__(self, count: int) -> None:
        super().__init__(f"a journal entry needs at least two lines, got {count}")


class ZeroAmountLineError(JournalError):
    def __init__(self) -> None:
        super().__init__("journal lines must carry a positive amount")


class UnbalancedJournalError(JournalError):
    def __init__(self, debits: Money, credits: Money) -> None:
        super().__init__(
            f"journal is unbalanced for {debits.currency.value}:"
            f" debits={debits.amount} credits={credits.amount}"
        )
        self.debits = debits
        self.credits = credits


class MixedCurrencyJournalError(JournalError):
    def __init__(self, currencies: set[Currency]) -> None:
        super().__init__(
            "journal lines must share one currency, got "
            f"{sorted(c.value for c in currencies)}"
        )
        self.currencies = currencies


class PostingOperationError(JournalError):
    """Base class of posting-operation (idempotency record) violations."""


class OperationRequestMismatchError(PostingOperationError):
    def __init__(self, operation_id: str) -> None:
        super().__init__(
            f"operation {operation_id!r} was already recorded with a different"
            " request; resend the original request or use a new operation id"
        )


class BookingError(JournalError):
    """Base class of refusals to book one of the bank's operations as asked."""


class SameAccountTransferError(BookingError):
    def __init__(self, reference: object) -> None:
        super().__init__(
            f"a transfer needs two accounts: {reference!r} is both where it comes from"
            " and where it goes"
        )


class NotACustomerAccountError(BookingError):
    """One of the ledger's own accounts was given where a customer's belongs."""

    def __init__(self, reference: object) -> None:
        super().__init__(
            f"account {reference!r} is one of the ledger's own accounts, not a customer's"
        )


class InterestExceedsPaymentError(BookingError):
    """A repayment cannot be more interest than it pays."""

    def __init__(self, interest: int, amount: int) -> None:
        super().__init__(f"a repayment of {amount} cannot contain {interest} of interest")


class UnknownOperationError(PostingOperationError):
    """No posted entry exists under this operation id."""

    def __init__(self, operation_id: object, refusal: str | None = None) -> None:
        if refusal is None:
            super().__init__(
                f"operation {operation_id!r} is unknown: nothing was posted under it"
            )
        else:
            super().__init__(
                f"operation {operation_id!r} was refused ({refusal});"
                " nothing was posted under it"
            )
        self.refusal = refusal


class CorrectionError(JournalError):
    """Base class of reversal and adjustment violations.

    A correction is a new entry that undoes or corrects an earlier one; the
    earlier entry is never touched.
    """


class CorrectionReasonRequiredError(CorrectionError):
    def __init__(self) -> None:
        super().__init__("a reversal or an adjustment must say why it was made")


class CorrectionRequesterRequiredError(CorrectionError):
    def __init__(self) -> None:
        super().__init__("a reversal or an adjustment must say who asked for it")


class ReversalOfReversalError(CorrectionError):
    """A reversal is never undone by reversing it: post the entry again instead."""

    def __init__(self, entry_id: object) -> None:
        super().__init__(f"entry {entry_id} is itself a reversal; it cannot be reversed")


class AdjustmentOfReversalError(CorrectionError):
    def __init__(self, entry_id: object) -> None:
        super().__init__(f"entry {entry_id} is a reversal; it cannot be adjusted")


class AdjustmentOutsideOriginalError(CorrectionError):
    """The adjustment touches an account its original entry never touched."""

    def __init__(self, entry_id: object, accounts: list[str]) -> None:
        super().__init__(
            f"an adjustment of entry {entry_id} may only touch the accounts of that"
            f" entry; {', '.join(accounts)} are not among them"
        )
        self.accounts = accounts


class EntryAlreadyReversedError(CorrectionError):
    """An entry is reversed at most once."""

    def __init__(
        self, entry_id: object, reversal_entry_id: object, reversal_operation_id: object
    ) -> None:
        super().__init__(
            f"entry {entry_id} is already reversed by entry {reversal_entry_id}"
            f" (operation {reversal_operation_id!r})"
        )
        self.entry_id = entry_id
        self.reversal_entry_id = reversal_entry_id
        self.reversal_operation_id = reversal_operation_id


class EntryHasAdjustmentsError(CorrectionError):
    """An entry that has adjustments of its own is not reversed until they are.

    Corrections are undone in the opposite of the order they were made:
    reversing an entry under a live adjustment would leave that adjustment
    correcting nothing (a waived fee would stay waived while the fee itself
    is handed back).
    """

    def __init__(self, entry_id: object, adjustments: list[object]) -> None:
        super().__init__(
            f"entry {entry_id} still has adjustments of its own"
            f" ({', '.join(str(adjustment) for adjustment in adjustments)});"
            " reverse them first"
        )
        self.entry_id = entry_id
        self.adjustments = adjustments
