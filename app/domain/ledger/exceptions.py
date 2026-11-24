"""Domain exceptions of the ledger's journal rules.

All inherit ValueError-family: constructing an invalid journal entry is a
caller input problem, not an infrastructure failure.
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


class AccountError(JournalError):
    """Base class of ledger-account rule violations."""


class AccountCurrencyMismatchError(AccountError):
    def __init__(self, reference: str) -> None:
        super().__init__(f"account {reference!r} holds a single currency per v1")


class InactiveAccountError(AccountError):
    def __init__(self, reference: str, status: str) -> None:
        super().__init__(
            f"account {reference!r} is {status}; only ACTIVE accounts accept postings"
        )


class FloorBreachError(AccountError):
    """A movement would leave the account with less AVAILABLE than its floor.

    ``resulting_balance`` is the available balance the account would be left
    with: its balance minus everything held by active reservations.
    """

    def __init__(self, reference: str, resulting_balance: int, floor: int) -> None:
        super().__init__(
            f"would leave account {reference!r} with {resulting_balance} available,"
            f" below its floor of {floor}"
        )
        self.resulting_balance = resulting_balance
        self.floor = floor


class InsufficientAvailableBalanceError(AccountError):
    """A hold cannot be placed: too little of the balance is available."""

    def __init__(
        self, reference: str, available: int, requested: int, floor: int
    ) -> None:
        super().__init__(
            f"account {reference!r} has {available} available; holding {requested}"
            f" would leave less than its floor of {floor}"
        )
        self.available = available
        self.requested = requested
        self.floor = floor


class InvalidAccountTransitionError(AccountError):
    def __init__(self, from_status: str, to_status: str) -> None:
        super().__init__(f"cannot transition account {from_status} -> {to_status}")


class AccountNotProvisionedError(AccountError):
    def __init__(self, reference: str) -> None:
        super().__init__(f"account {reference!r} is not provisioned in the ledger")


class PostingOperationError(JournalError):
    """Base class of posting-operation (idempotency record) violations."""


class OperationRequestMismatchError(PostingOperationError):
    def __init__(self, operation_id: str) -> None:
        super().__init__(
            f"operation {operation_id!r} was already recorded with a different"
            " request; resend the original request or use a new operation id"
        )


class NonZeroBalanceCloseError(AccountError):
    def __init__(self, reference: str, balance: int) -> None:
        super().__init__(
            f"account {reference!r} cannot close with balance {balance};"
            " move the funds first"
        )


class ReservationError(JournalError):
    """Base class of reservation (hold) rule violations."""


class ReservationNotFoundError(ReservationError):
    def __init__(self, reservation_id: object) -> None:
        super().__init__(f"reservation {reservation_id!r} does not exist")


class InvalidReservationError(ReservationError):
    """The reservation cannot exist as asked (empty, or already expired)."""


class InvalidReservationTransitionError(ReservationError):
    def __init__(self, from_status: str, to_status: str) -> None:
        super().__init__(f"cannot transition reservation {from_status} -> {to_status}")


class ReservationNotActiveError(ReservationError):
    """The reservation already ended: nothing can be captured or released."""

    def __init__(self, reservation_id: object, status: str) -> None:
        super().__init__(
            f"reservation {reservation_id} is {status};"
            " only an ACTIVE reservation can be captured or released"
        )
        self.status = status


class CaptureExceedsHoldError(ReservationError):
    """The capture entry takes more from the account than was held."""

    def __init__(self, requested: int, held: int) -> None:
        super().__init__(
            f"the capture takes {requested} from the account, more than the {held} held"
        )
        self.requested = requested
        self.held = held


class InvalidCaptureEntryError(ReservationError):
    def __init__(self) -> None:
        super().__init__("the capture entry must take funds from the reserved account")
