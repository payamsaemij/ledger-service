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
