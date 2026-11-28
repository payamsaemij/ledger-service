"""The ledger bounded context, and the names the other layers import.

Four packages, grouped by topic; this file re-exports their public names.
- ``value_objects``: currency, direction, money, operation ids and account
  references. The leaf of the domain: it imports nothing from the other three.
- ``journal``: entries and their lines, applying an entry to accounts, the
  balance projection, the posting operation and its request fingerprint, the
  statement read model, and the root of the domain's errors.
- ``accounts``: the account aggregate and the chart of accounts.
- ``reservations``: the reservation (hold) aggregate.

Each topic keeps its own ``exceptions`` and its ``repository`` contract
beside the objects they belong to.

Two rules span two packages, so two pairs depend on each other: an entry is
applied to accounts (``journal`` and ``accounts``), and request fingerprints
are shared by posting operations and reservations (``journal`` and
``reservations``). No module ever imports one that imports it back.

Zero imports from outside the standard library: the domain stays pure so
its rules stay testable without FastAPI, SQLAlchemy or a database.
"""

from app.domain.ledger.accounts.account import (
    BANK_ACCOUNT_STATUSES,
    LedgerAccount,
    LedgerAccountStatus,
)
from app.domain.ledger.accounts.chart import (
    CASH_CONTROL,
    CUSTOMER_DEPOSITS_CONTROL,
    EXTERNAL_RAIL_CONTROL,
    FEE_INCOME_CONTROL,
    INTEREST_INCOME_CONTROL,
    LOANS_CONTROL,
    ChartAccount,
    ChartAccountStatus,
    ChartOfAccounts,
    default_chart,
)
from app.domain.ledger.accounts.classification import AccountClassification
from app.domain.ledger.accounts.exceptions import (
    AccountCurrencyMismatchError,
    AccountError,
    AccountNotProvisionedError,
    ChartCycleError,
    ChartError,
    FloorBreachError,
    InactiveAccountError,
    InactiveChartAccountError,
    InsufficientAvailableBalanceError,
    InvalidAccountTransitionError,
    StaleAccountStatusError,
    UnknownChartAccountError,
)
from app.domain.ledger.accounts.repository import LedgerAccountRepository
from app.domain.ledger.journal.booking import (
    ExternalTransferPosting,
    LoanDisbursementPosting,
    LoanRepaymentPosting,
    Posting,
    TransferPosting,
)
from app.domain.ledger.journal.exceptions import (
    AdjustmentOfReversalError,
    AdjustmentOutsideOriginalError,
    BookingError,
    CorrectionError,
    CorrectionReasonRequiredError,
    CorrectionRequesterRequiredError,
    EntryAlreadyReversedError,
    EntryHasAdjustmentsError,
    InterestExceedsPaymentError,
    JournalError,
    MixedCurrencyJournalError,
    NotACustomerAccountError,
    OperationRequestMismatchError,
    PostingOperationError,
    ReversalOfReversalError,
    SameAccountTransferError,
    TooFewLinesError,
    UnbalancedJournalError,
    UnknownOperationError,
    ZeroAmountLineError,
)
from app.domain.ledger.journal.fingerprint import RequestFingerprint
from app.domain.ledger.journal.journal import JournalEntry, JournalLine, PostingKind
from app.domain.ledger.journal.posting import AppliedPosting, apply_entry
from app.domain.ledger.journal.posting_operation import PostingOperation, RejectionReason
from app.domain.ledger.journal.projection import net_movement
from app.domain.ledger.journal.repository import JournalEntryRepository, PostingOperationRepository
from app.domain.ledger.journal.statement import StatementKey, StatementLine, StatementSlice
from app.domain.ledger.reservations.exceptions import (
    CaptureExceedsHoldError,
    InvalidCaptureEntryError,
    InvalidReservationError,
    InvalidReservationTransitionError,
    ReservationError,
    ReservationNotActiveError,
    ReservationNotFoundError,
)
from app.domain.ledger.reservations.repository import ReservationRepository
from app.domain.ledger.reservations.reservation import (
    Reservation,
    ReservationChange,
    ReservationStatus,
)
from app.domain.ledger.value_objects.account_reference import AccountReference, own_accounts
from app.domain.ledger.value_objects.currency import Currency
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money
from app.domain.ledger.value_objects.operation_id import OperationId

__all__ = [
    "AccountClassification",
    "AccountCurrencyMismatchError",
    "AccountError",
    "AccountNotProvisionedError",
    "AccountReference",
    "AdjustmentOfReversalError",
    "AdjustmentOutsideOriginalError",
    "AppliedPosting",
    "BANK_ACCOUNT_STATUSES",
    "BookingError",
    "CaptureExceedsHoldError",
    "CASH_CONTROL",
    "ChartAccount",
    "ChartAccountStatus",
    "ChartCycleError",
    "ChartError",
    "ChartOfAccounts",
    "CorrectionError",
    "CorrectionReasonRequiredError",
    "CorrectionRequesterRequiredError",
    "Currency",
    "CUSTOMER_DEPOSITS_CONTROL",
    "Direction",
    "EntryAlreadyReversedError",
    "EntryHasAdjustmentsError",
    "EXTERNAL_RAIL_CONTROL",
    "ExternalTransferPosting",
    "FEE_INCOME_CONTROL",
    "FloorBreachError",
    "InactiveAccountError",
    "InactiveChartAccountError",
    "InsufficientAvailableBalanceError",
    "INTEREST_INCOME_CONTROL",
    "InterestExceedsPaymentError",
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
    "LoanDisbursementPosting",
    "LoanRepaymentPosting",
    "LOANS_CONTROL",
    "MixedCurrencyJournalError",
    "Money",
    "NotACustomerAccountError",
    "OperationId",
    "OperationRequestMismatchError",
    "own_accounts",
    "Posting",
    "PostingKind",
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
    "ReversalOfReversalError",
    "ReservationStatus",
    "SameAccountTransferError",
    "StaleAccountStatusError",
    "StatementKey",
    "StatementLine",
    "StatementSlice",
    "TooFewLinesError",
    "TransferPosting",
    "UnbalancedJournalError",
    "UnknownChartAccountError",
    "UnknownOperationError",
    "ZeroAmountLineError",
    "apply_entry",
    "default_chart",
    "net_movement",
]
