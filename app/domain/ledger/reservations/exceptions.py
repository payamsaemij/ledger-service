"""The errors of the reservation (hold) rules.

Every one inherits the ledger's root error, ``JournalError``.
"""

from app.domain.ledger.journal.exceptions import JournalError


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
