"""The ledger bounded context: value objects, the journal and account
aggregates, the chart of accounts and their rules.

Zero imports from outside the standard library: the domain stays pure so
its rules stay testable without FastAPI, SQLAlchemy or a database.
"""

from app.domain.ledger.account import LedgerAccount, LedgerAccountStatus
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
    AccountCurrencyMismatchError,
    AccountError,
    ChartCycleError,
    ChartError,
    FloorBreachError,
    InactiveAccountError,
    InactiveChartAccountError,
    InvalidAccountTransitionError,
    JournalError,
    MixedCurrencyJournalError,
    NonZeroBalanceCloseError,
    TooFewLinesError,
    UnbalancedJournalError,
    UnknownChartAccountError,
    ZeroAmountLineError,
)
from app.domain.ledger.journal import JournalEntry, JournalLine
from app.domain.ledger.money import Money
from app.domain.ledger.operation_id import OperationId
from app.domain.ledger.repository import (
    JournalEntryRepository,
    LedgerAccountRepository,
)

__all__ = [
    "AccountClassification",
    "AccountCurrencyMismatchError",
    "AccountError",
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
    "FloorBreachError",
    "InactiveAccountError",
    "InactiveChartAccountError",
    "InvalidAccountTransitionError",
    "JournalEntry",
    "JournalEntryRepository",
    "JournalError",
    "JournalLine",
    "LedgerAccount",
    "LedgerAccountRepository",
    "LedgerAccountStatus",
    "MixedCurrencyJournalError",
    "Money",
    "NonZeroBalanceCloseError",
    "OperationId",
    "TooFewLinesError",
    "UnknownChartAccountError",
    "UnbalancedJournalError",
    "ZeroAmountLineError",
    "default_chart",
]
