"""The ledger bounded context: value objects, the journal and account
aggregates, the chart of accounts, the posting rules and their errors.

Zero imports from outside the standard library: the domain stays pure so
its rules stay testable without FastAPI, SQLAlchemy or a database.
"""

from app.domain.ledger.account import LedgerAccount, LedgerAccountStatus
from app.domain.ledger.account_reference import AccountReference
from app.domain.ledger.chart import (
    CASH_CONTROL,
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
    AccountNotProvisionedError,
    CaptureExceedsHoldError,
    ChartCycleError,
    ChartError,
    FloorBreachError,
    InactiveAccountError,
    InactiveChartAccountError,
    InsufficientAvailableBalanceError,
    InvalidAccountTransitionError,
    InvalidCaptureEntryError,
    InvalidReservationError,
    InvalidReservationTransitionError,
    JournalError,
    MixedCurrencyJournalError,
    NonZeroBalanceCloseError,
    OperationRequestMismatchError,
    PostingOperationError,
    ReservationError,
    ReservationNotActiveError,
    ReservationNotFoundError,
    TooFewLinesError,
    UnbalancedJournalError,
    UnknownChartAccountError,
    ZeroAmountLineError,
)
from app.domain.ledger.fingerprint import RequestFingerprint
from app.domain.ledger.journal import JournalEntry, JournalLine
from app.domain.ledger.money import Money
from app.domain.ledger.operation_id import OperationId
from app.domain.ledger.posting import AppliedPosting, apply_entry
from app.domain.ledger.posting_operation import PostingOperation, RejectionReason
from app.domain.ledger.projection import net_movement
from app.domain.ledger.repository import (
    JournalEntryRepository,
    LedgerAccountRepository,
    PostingOperationRepository,
    ReservationRepository,
)
from app.domain.ledger.reservation import (
    Reservation,
    ReservationChange,
    ReservationStatus,
)
from app.domain.ledger.statement import StatementKey, StatementLine, StatementSlice

__all__ = [
    "AccountClassification",
    "AccountCurrencyMismatchError",
    "AccountError",
    "AccountNotProvisionedError",
    "AccountReference",
    "AppliedPosting",
    "CaptureExceedsHoldError",
    "CASH_CONTROL",
    "ChartAccount",
    "ChartAccountStatus",
    "ChartCycleError",
    "ChartError",
    "ChartOfAccounts",
    "Currency",
    "CUSTOMER_DEPOSITS_CONTROL",
    "Direction",
    "EXTERNAL_RAIL_CONTROL",
    "FEE_INCOME_CONTROL",
    "FloorBreachError",
    "InactiveAccountError",
    "InactiveChartAccountError",
    "InsufficientAvailableBalanceError",
    "InvalidAccountTransitionError",
    "InvalidCaptureEntryError",
    "InvalidReservationError",
    "InvalidReservationTransitionError",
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
    "OperationRequestMismatchError",
    "PostingOperation",
    "PostingOperationError",
    "PostingOperationRepository",
    "RejectionReason",
    "RequestFingerprint",
    "Reservation",
    "ReservationChange",
    "ReservationError",
    "ReservationNotActiveError",
    "ReservationNotFoundError",
    "ReservationRepository",
    "ReservationStatus",
    "StatementKey",
    "StatementLine",
    "StatementSlice",
    "TooFewLinesError",
    "UnbalancedJournalError",
    "UnknownChartAccountError",
    "ZeroAmountLineError",
    "apply_entry",
    "default_chart",
    "net_movement",
]
