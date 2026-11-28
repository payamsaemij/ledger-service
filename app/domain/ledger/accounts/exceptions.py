"""The errors of the chart-of-accounts and ledger-account rules.

Every one inherits the ledger's root error, ``JournalError``.
"""

from app.domain.ledger.journal.exceptions import JournalError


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
    """The account's status does not let money move through it this way."""

    def __init__(self, reference: str, status: str) -> None:
        super().__init__(
            f"account {reference!r} is {status} and does not accept this movement"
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


class StaleAccountStatusError(AccountError):
    """A reported status change is older than the one the account already carries."""

    def __init__(self, reference: str, status: str, reported: str) -> None:
        super().__init__(
            f"account {reference!r} is already {status}; a change to {reported}"
            " dated before that is stale"
        )
        self.status = status
        self.reported = reported
