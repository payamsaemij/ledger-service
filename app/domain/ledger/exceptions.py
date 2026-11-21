"""Domain exceptions of the ledger's journal rules.

All inherit ValueError-family: constructing an invalid journal entry is a
caller input problem, not an infrastructure failure.
"""

from app.domain.ledger.currency import Currency
from app.domain.ledger.money import Money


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


class ChartError(JournalError):
    """Base class of chart-construction violations."""


class ChartCycleError(ChartError):
    def __init__(self, code: str) -> None:
        super().__init__(f"chart hierarchy contains a cycle through {code!r}")


class UnknownChartAccountError(ChartError):
    def __init__(self, code: str) -> None:
        super().__init__(f"unknown chart account {code!r}")


class InactiveChartAccountError(ChartError):
    def __init__(self, code: str) -> None:
        super().__init__(f"chart account {code!r} is retired; postings are not allowed")
