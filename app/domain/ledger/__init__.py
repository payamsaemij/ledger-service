"""The ledger bounded context: value objects, the journal aggregate and
its rules.

Zero imports from outside the standard library: the domain stays pure so
its rules stay testable without FastAPI, SQLAlchemy or a database.
"""

from app.domain.ledger.account_reference import AccountReference
from app.domain.ledger.chart import (
    CUSTOMER_DEPOSITS_CONTROL,
    EXTERNAL_RAIL_CONTROL,
    FEE_INCOME_CONTROL,
    ChartAccount,
    ChartAccountStatus,
    ChartOfAccounts,
    default_chart,
)
from app.domain.ledger.classification import AccountClassification
from app.domain.ledger.currency import Currency
from app.domain.ledger.direction import Direction
from app.domain.ledger.exceptions import (
    ChartCycleError,
    ChartError,
    InactiveChartAccountError,
    JournalError,
    MixedCurrencyJournalError,
    TooFewLinesError,
    UnbalancedJournalError,
    UnknownChartAccountError,
    ZeroAmountLineError,
)
from app.domain.ledger.journal import JournalEntry, JournalLine
from app.domain.ledger.money import Money
from app.domain.ledger.operation_id import OperationId
from app.domain.ledger.repository import JournalEntryRepository

__all__ = [
    "AccountClassification",
    "AccountReference",
    "CUSTOMER_DEPOSITS_CONTROL",
    "EXTERNAL_RAIL_CONTROL",
    "FEE_INCOME_CONTROL",
    "ChartAccount",
    "ChartAccountStatus",
    "ChartCycleError",
    "ChartError",
    "ChartOfAccounts",
    "Currency",
    "Direction",
    "InactiveChartAccountError",
    "JournalEntry",
    "JournalEntryRepository",
    "JournalError",
    "JournalLine",
    "MixedCurrencyJournalError",
    "Money",
    "OperationId",
    "TooFewLinesError",
    "UnknownChartAccountError",
    "UnbalancedJournalError",
    "ZeroAmountLineError",
    "default_chart",
]
