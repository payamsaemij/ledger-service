"""Reservation aggregate rules — placing a hold, the three ways it ends, its shape."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.domain.ledger import (
    AccountReference,
    CaptureExceedsHoldError,
    Currency,
    InvalidReservationError,
    Money,
    OperationId,
    OperationRequestMismatchError,
    RequestFingerprint,
    Reservation,
    ReservationNotActiveError,
    ReservationStatus,
)

ALICE = AccountReference("901019700101123456")
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
IN_AN_HOUR = NOW + timedelta(hours=1)
IN_TWO_HOURS = NOW + timedelta(hours=2)


def _irr(amount: int) -> Money:
    return Money(amount, Currency.IRR)


def _placed(
    *, amount: int = 100, expires_at: datetime = IN_AN_HOUR, operation: str = "hold-1", **extra
) -> Reservation:
    return Reservation.place(
        account=ALICE,
        amount=_irr(amount),
        expires_at=expires_at,
        operation_id=OperationId(operation),
        now=NOW,
        **extra,
    )


def _captured(hold: Reservation | None = None, amount: int = 60) -> Reservation:
    return (hold or _placed()).capture(_irr(amount), uuid4(), now=IN_AN_HOUR)


def _released(hold: Reservation | None = None) -> Reservation:
    return (hold or _placed()).release(now=IN_AN_HOUR)


def _expired(hold: Reservation | None = None) -> Reservation:
    return (hold or _placed()).expire(now=IN_AN_HOUR)


# --- placing a hold ----------------------------------------------------------


def test_a_placed_hold_is_active_and_remembers_its_request() -> None:
    hold = _placed(reason="card authorisation", reference="transfer-42")

    assert hold.status is ReservationStatus.ACTIVE
    assert hold.is_active
    assert (hold.account, hold.amount) == (ALICE, _irr(100))
    assert (hold.created_at, hold.expires_at) == (NOW, IN_AN_HOUR)
    assert hold.ended_at is None and hold.captured_amount is None
    assert hold.journal_entry_id is None
    assert (hold.reason, hold.reference) == ("card authorisation", "transfer-42")
    assert hold.request_fingerprint == RequestFingerprint.of_reservation(ALICE, 100, IN_AN_HOUR)


def test_every_hold_gets_its_own_id() -> None:
    assert _placed().reservation_id != _placed().reservation_id


def test_a_hold_must_expire_in_the_future() -> None:
    with pytest.raises(InvalidReservationError, match="expire in the future"):
        _placed(expires_at=NOW)
    with pytest.raises(InvalidReservationError, match="expire in the future"):
        _placed(expires_at=NOW - timedelta(seconds=1))


def test_a_hold_must_hold_a_positive_amount() -> None:
    with pytest.raises(InvalidReservationError, match="positive amount"):
        _placed(amount=0)


def test_a_hold_cannot_be_placed_on_an_unknowable_instant() -> None:
    naive = datetime(2026, 1, 1, 13, 0)  # no time zone: which 13:00?

    with pytest.raises(InvalidReservationError, match="timezone-aware"):
        _placed(expires_at=naive)


def test_blank_descriptions_are_no_descriptions() -> None:
    hold = _placed(reason="   ", reference="")

    assert hold.reason is None and hold.reference is None


def test_the_same_operation_plays_back_only_its_own_request() -> None:
    hold = _placed()

    hold.require_same_request(RequestFingerprint.of_reservation(ALICE, 100, IN_AN_HOUR))

    with pytest.raises(OperationRequestMismatchError, match="different request"):
        hold.require_same_request(RequestFingerprint.of_reservation(ALICE, 200, IN_AN_HOUR))
    with pytest.raises(OperationRequestMismatchError, match="different request"):
        hold.require_same_request(RequestFingerprint.of_reservation(ALICE, 100, IN_TWO_HOURS))


# --- the three ways a hold ends ----------------------------------------------


def test_capture_takes_at_most_the_whole_hold() -> None:
    entry_id = uuid4()
    hold = _placed(amount=100)

    captured = hold.capture(_irr(60), entry_id, now=IN_AN_HOUR)

    assert captured.status is ReservationStatus.CAPTURED
    assert not captured.is_active
    assert (captured.captured_amount, captured.journal_entry_id) == (_irr(60), entry_id)
    assert captured.ended_at == IN_AN_HOUR
    assert captured.amount == _irr(100)  # the hold itself is history: unchanged
    assert hold.status is ReservationStatus.ACTIVE  # the original is untouched


def test_the_whole_hold_may_be_captured() -> None:
    assert _captured(amount=100).captured_amount == _irr(100)


def test_capture_refuses_more_less_or_nothing() -> None:
    with pytest.raises(CaptureExceedsHoldError) as too_much:
        _captured(amount=101)
    assert (too_much.value.requested, too_much.value.held) == (101, 100)
    with pytest.raises(CaptureExceedsHoldError):
        _captured(amount=0)


def test_release_lifts_the_hold_without_taking_anything() -> None:
    released = _released()

    assert released.status is ReservationStatus.RELEASED
    assert released.ended_at == IN_AN_HOUR
    assert released.captured_amount is None and released.journal_entry_id is None


def test_expire_lifts_the_hold_once_its_time_has_passed() -> None:
    expired = _expired()

    assert expired.status is ReservationStatus.EXPIRED
    assert expired.ended_at == IN_AN_HOUR  # exactly at expires_at is already too late
    assert expired.captured_amount is None


def test_a_hold_that_has_not_expired_cannot_be_expired() -> None:
    with pytest.raises(InvalidReservationError, match="has not expired yet"):
        _placed().expire(now=IN_AN_HOUR - timedelta(microseconds=1))


def test_an_ended_hold_can_never_change_again() -> None:
    ended = {"captured": _captured(), "released": _released(), "expired": _expired()}
    for label, hold in ended.items():
        with pytest.raises(ReservationNotActiveError, match=label.upper().replace("ED", "")) as info:
            hold.capture(_irr(1), uuid4(), now=IN_TWO_HOURS)
        assert info.value.status == hold.status.value
        with pytest.raises(ReservationNotActiveError):
            hold.release(now=IN_TWO_HOURS)
        with pytest.raises(ReservationNotActiveError):
            hold.expire(now=IN_TWO_HOURS)


# --- shape and audit ---------------------------------------------------------


def test_an_inconsistent_reservation_cannot_even_be_built() -> None:
    """The shape rules run on construction, so no code path can produce a
    reservation whose state contradicts its data."""
    from dataclasses import replace

    active, entry = _placed(), uuid4()
    with pytest.raises(InvalidReservationError, match="ACTIVE but already has an outcome"):
        replace(active, ended_at=IN_AN_HOUR)
    with pytest.raises(InvalidReservationError, match="ACTIVE but already has an outcome"):
        replace(active, captured_amount=_irr(10))
    with pytest.raises(InvalidReservationError, match="ACTIVE but points at a journal entry"):
        replace(active, journal_entry_id=entry)
    with pytest.raises(InvalidReservationError, match="RELEASED but has no end time"):
        replace(_released(), ended_at=None)
    with pytest.raises(InvalidReservationError, match="CAPTURED without a posted capture"):
        replace(_captured(), journal_entry_id=None)
    with pytest.raises(InvalidReservationError, match="CAPTURED without a posted capture"):
        replace(_captured(), captured_amount=None)
    with pytest.raises(CaptureExceedsHoldError):
        replace(_captured(), captured_amount=_irr(150))
    with pytest.raises(InvalidReservationError, match="RELEASED but took funds"):
        replace(_released(), captured_amount=_irr(10))
    with pytest.raises(InvalidReservationError, match="EXPIRED but took funds"):
        replace(_expired(), journal_entry_id=entry)
    with pytest.raises(InvalidReservationError, match="expire after it is placed"):
        replace(active, expires_at=NOW - timedelta(days=1))


def test_every_change_is_recorded_with_what_it_changed_from() -> None:
    hold = _placed(reason="card authorisation")
    placed_record = hold.change_record(from_status=None, reason=hold.reason)
    captured = hold.capture(_irr(60), uuid4(), now=IN_AN_HOUR)
    capture_record = captured.change_record(
        from_status=ReservationStatus.ACTIVE, reason="captured 60 of 100"
    )
    released_record = _released(hold).change_record(
        from_status=ReservationStatus.ACTIVE, reason="transfer cancelled"
    )

    assert (placed_record.from_status, placed_record.to_status) == (None, ReservationStatus.ACTIVE)
    assert placed_record.changed_at == NOW
    assert placed_record.reservation_id == hold.reservation_id
    assert placed_record.amount == _irr(100)
    assert (capture_record.from_status, capture_record.to_status) == (
        ReservationStatus.ACTIVE,
        ReservationStatus.CAPTURED,
    )
    assert capture_record.changed_at == IN_AN_HOUR
    assert capture_record.reason == "captured 60 of 100"
    assert released_record.to_status is ReservationStatus.RELEASED
    assert released_record.reason == "transfer cancelled"
