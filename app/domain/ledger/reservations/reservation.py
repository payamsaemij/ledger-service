"""Reservation — a hold on part of an account's balance (Issue 10).

A reservation keeps an amount of an account's balance out of reach WITHOUT
moving it. Nothing is posted and the account's balance does not change;
only its ``reserved`` rises, so its available balance
(``balance - reserved``) falls. Held money cannot be spent by anything
else until the reservation ends, which happens in one of three ways:

- ``capture``: the held money is taken. A journal entry is posted (the
  account's share of it may take at most the held amount) and whatever was
  not taken is given back in the same transaction.
- ``release``: the hold is lifted and nothing moves.
- ``expire``: the hold is lifted by the ledger because ``expires_at``
  passed, and nothing moves.

ACTIVE is the only state a reservation can leave. The three others are
terminal: a capture is undone by reversing its journal entry (Issue 11),
never by reopening the reservation.
"""

import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from typing import Self
from uuid import UUID

from app.domain.ledger.journal.exceptions import OperationRequestMismatchError
from app.domain.ledger.journal.fingerprint import RequestFingerprint
from app.domain.ledger.reservations.exceptions import (
    CaptureExceedsHoldError,
    InvalidReservationError,
    ReservationNotActiveError,
)
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.money import Money
from app.domain.ledger.value_objects.operation_id import OperationId


class ReservationStatus(str, Enum):
    ACTIVE = "ACTIVE"  # funds are held
    CAPTURED = "CAPTURED"  # funds were taken (a journal entry was posted)
    RELEASED = "RELEASED"  # the hold was lifted, nothing moved
    EXPIRED = "EXPIRED"  # the hold lapsed, nothing moved


@dataclass(frozen=True, slots=True)
class Reservation:
    """A hold of ``amount`` on ``account`` and everything known about its end."""

    reservation_id: UUID
    account: AccountReference
    amount: Money
    status: ReservationStatus
    expires_at: datetime
    created_at: datetime
    #: The caller's operation id of the request that placed the hold: the
    #: idempotency key, so a retried request never holds the funds twice.
    operation_id: OperationId
    request_fingerprint: RequestFingerprint
    captured_amount: Money | None = None
    journal_entry_id: UUID | None = None
    ended_at: datetime | None = None
    reason: str | None = None
    #: The caller's business reference (a transfer id, a loan id, ...).
    reference: str | None = None

    def __post_init__(self) -> None:
        if not self.amount.is_positive():
            raise InvalidReservationError("a reservation must hold a positive amount")
        _require_aware(self.expires_at, "expires_at")
        _require_aware(self.created_at, "created_at")
        if self.expires_at <= self.created_at:
            raise InvalidReservationError("a reservation must expire after it is placed")
        if self.status is ReservationStatus.ACTIVE:
            if self.ended_at is not None or self.captured_amount is not None:
                raise InvalidReservationError(
                    f"reservation {self.reservation_id} is ACTIVE but already has an outcome"
                )
            if self.journal_entry_id is not None:
                raise InvalidReservationError(
                    f"reservation {self.reservation_id} is ACTIVE but points at a journal entry"
                )
            return
        if self.ended_at is None:
            raise InvalidReservationError(
                f"reservation {self.reservation_id} is {self.status.value} but has no end time"
            )
        _require_aware(self.ended_at, "ended_at")
        if self.status is ReservationStatus.CAPTURED:
            captured, entry = self.captured_amount, self.journal_entry_id
            if captured is None or entry is None or not captured.is_positive():
                raise InvalidReservationError(
                    f"reservation {self.reservation_id} is CAPTURED without a posted capture"
                )
            if captured.amount > self.amount.amount:
                raise CaptureExceedsHoldError(captured.amount, self.amount.amount)
        elif self.captured_amount is not None or self.journal_entry_id is not None:
            raise InvalidReservationError(
                f"reservation {self.reservation_id} is {self.status.value} but took funds"
            )

    @property
    def is_active(self) -> bool:
        return self.status is ReservationStatus.ACTIVE

    @classmethod
    def place(
        cls,
        *,
        account: AccountReference,
        amount: Money,
        expires_at: datetime,
        operation_id: OperationId,
        now: datetime,
        reason: str | None = None,
        reference: str | None = None,
    ) -> Self:
        """An ACTIVE reservation placed at ``now``.

        A hold must expire in the future: one that is already over would
        free nothing. ``operation_id`` is the caller's idempotency key for
        this request.
        """
        _require_aware(expires_at, "expires_at")
        _require_aware(now, "now")
        if expires_at <= now:
            raise InvalidReservationError("a reservation must expire in the future")
        return cls(
            reservation_id=uuid.uuid4(),
            account=account,
            amount=amount,
            status=ReservationStatus.ACTIVE,
            expires_at=expires_at,
            created_at=now,
            operation_id=operation_id,
            request_fingerprint=RequestFingerprint.of_reservation(
                account, amount.amount, expires_at
            ),
            reason=_or_none(reason),
            reference=_or_none(reference),
        )

    def require_same_request(self, fingerprint: RequestFingerprint) -> None:
        """Refuse a replay that is not the request that placed the hold."""
        if fingerprint != self.request_fingerprint:
            raise OperationRequestMismatchError(str(self.operation_id))

    def capture(self, captured_amount: Money, journal_entry_id: UUID, *, now: datetime) -> Self:
        """Take ``captured_amount`` of the held funds through a posted entry.

        At most the whole hold may be taken; the rest is given back.
        """
        self._require_active()
        _require_aware(now, "now")
        if captured_amount.currency is not self.amount.currency:
            raise InvalidReservationError("the capture must be in the reservation's currency")
        if not captured_amount.is_positive() or captured_amount.amount > self.amount.amount:
            raise CaptureExceedsHoldError(captured_amount.amount, self.amount.amount)
        return replace(
            self,
            status=ReservationStatus.CAPTURED,
            captured_amount=captured_amount,
            journal_entry_id=journal_entry_id,
            ended_at=now,
        )

    def release(self, *, now: datetime) -> Self:
        """Lift the hold; nothing moves."""
        self._require_active()
        _require_aware(now, "now")
        return replace(self, status=ReservationStatus.RELEASED, ended_at=now)

    def expire(self, *, now: datetime) -> Self:
        """Lift the hold because it lapsed; nothing moves."""
        self._require_active()
        _require_aware(now, "now")
        if now < self.expires_at:
            raise InvalidReservationError(
                f"reservation {self.reservation_id} has not expired yet"
            )
        return replace(self, status=ReservationStatus.EXPIRED, ended_at=now)

    def change_record(
        self, *, from_status: ReservationStatus | None, reason: str | None = None
    ) -> ReservationChange:
        """The audit record of the change that produced this state."""
        ended_at: datetime = self.created_at  # a placement is recorded at creation
        if from_status is not None:
            if self.ended_at is None:
                raise InvalidReservationError(
                    f"reservation {self.reservation_id} is {self.status.value} but has no end time"
                )
            ended_at = self.ended_at
        return ReservationChange(
            reservation_id=self.reservation_id,
            account=self.account,
            from_status=from_status,
            to_status=self.status,
            amount=self.amount,
            changed_at=ended_at,
            reason=_or_none(reason),
        )

    def _require_active(self) -> None:
        if not self.is_active:
            raise ReservationNotActiveError(self.reservation_id, self.status.value)


@dataclass(frozen=True, slots=True)
class ReservationChange:
    """One transition of a reservation, kept forever (the audit trail).

    ``from_status`` is ``None`` for the record of the reservation being
    placed. The record is written in the SAME transaction as the change it
    describes, and is never updated or deleted.
    """

    reservation_id: UUID
    account: AccountReference
    from_status: ReservationStatus | None
    to_status: ReservationStatus
    amount: Money
    changed_at: datetime
    reason: str | None


def _require_aware(moment: datetime, name: str) -> None:
    if moment.utcoffset() is None:
        raise InvalidReservationError(f"{name} must be timezone-aware")


def _or_none(text: str | None) -> str | None:
    """Blank text is no text at all."""
    return text.strip() if text and text.strip() else None
