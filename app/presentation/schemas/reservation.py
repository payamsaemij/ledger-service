"""HTTP schemas of the reservation (hold) API.

A hold keeps part of an account's balance out of reach without moving it.
It ends in one of three ways: a capture (the funds are taken through a
journal entry), a release, or expiry. Amounts are integers in Rials, times
are UTC, and every time a caller sends must carry a time zone.
"""

from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.application.ledger.commands.post_journal import PostingVerdict
from app.domain.ledger import Direction, Reservation, ReservationStatus
from app.domain.ledger.value_objects.currency import Currency

#: The same shape rule as an operation id: the caller mints it.
_OPERATION_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9:_-]{0,127}$"


class ReservationCreateRequest(BaseModel):
    """A request to hold ``amount`` of the account until ``expires_at``."""

    operation_id: str = Field(
        pattern=_OPERATION_ID_PATTERN,
        description=(
            "Your idempotency key for this request. A request repeated with the"
            " same key never holds the funds twice; it answers with the hold it placed."
        ),
    )
    account_reference: str = Field(min_length=1, max_length=64)
    amount: int = Field(strict=True, gt=0, description="Rials to hold.")
    expires_at: datetime = Field(description="In the future, with a time zone.")
    reason: str | None = Field(default=None, max_length=500)
    reference: str | None = Field(
        default=None,
        max_length=128,
        description="Your business reference (a transfer id, a loan id, ...).",
    )

    @field_validator("expires_at")
    @classmethod
    def _in_utc(cls, value: datetime) -> datetime:
        # A time without a zone does not say which instant it means.
        if value.utcoffset() is None:
            raise ValueError("expires_at must carry a time zone")
        return value.astimezone(UTC)


class JournalLineRequest(BaseModel):
    """One leg of the journal entry a capture posts."""

    account_reference: str = Field(min_length=1, max_length=64)
    direction: Direction
    amount: int = Field(strict=True, gt=0, description="Rials. Always positive.")


class ReservationCaptureRequest(BaseModel):
    """The balanced journal entry that takes the held funds.

    The reserved account's share of the entry must be a decrease of at most
    the held amount; the rest of the hold is given back. All legs (the
    destination, a fee, ...) go in this one entry, so they post together.
    """

    lines: list[JournalLineRequest] = Field(min_length=2)


class ReservationReleaseRequest(BaseModel):
    """Lift the hold. The reason is kept in the audit trail."""

    reason: str = Field(min_length=1, max_length=500)


class ReservationRead(BaseModel):
    """A reservation and everything known about how it ended."""

    reservation_id: UUID
    account_reference: str
    amount: int
    currency: Currency
    status: ReservationStatus
    expires_at: datetime
    created_at: datetime
    ended_at: datetime | None
    captured_amount: int | None
    #: The journal entry a capture posted.
    journal_entry_id: UUID | None
    operation_id: str
    reason: str | None
    reference: str | None

    @field_validator("expires_at", "created_at", "ended_at")
    @classmethod
    def _in_utc(cls, value: datetime | None) -> datetime | None:
        return None if value is None else value.astimezone(UTC)


class CaptureRead(BaseModel):
    """What a capture did: the verdict of its posting and the hold as it stands."""

    verdict: PostingVerdict
    replayed: bool
    reservation: ReservationRead


def to_reservation_read(reservation: Reservation) -> ReservationRead:
    return ReservationRead(
        reservation_id=reservation.reservation_id,
        account_reference=str(reservation.account),
        amount=reservation.amount.amount,
        currency=reservation.amount.currency,
        status=reservation.status,
        expires_at=reservation.expires_at,
        created_at=reservation.created_at,
        ended_at=reservation.ended_at,
        captured_amount=(
            None
            if reservation.captured_amount is None
            else reservation.captured_amount.amount
        ),
        journal_entry_id=reservation.journal_entry_id,
        operation_id=str(reservation.operation_id),
        reason=reservation.reason,
        reference=reservation.reference,
    )
