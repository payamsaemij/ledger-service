"""Reservation use cases — holds, captures, releases and expiry (in-memory ports).

The PostgreSQL-backed guarantees (row locks under real parallelism, the
database constraints and triggers) are covered by the integration suite;
these tests pin the use cases' own logic: what each operation does to the
account's reserved and available amounts, how it records itself, and how
it answers a repeated request.

Every test starts from a world where Alice holds 1,000,000 and nothing is
reserved. ``NOW`` is the real moment the tests run at: the hold use cases
take it as their clock, and the posting use case reads the real clock
itself (by design, once it holds the locks) — so both agree on whether a
hold has lapsed. A hold lasts an hour from the moment it is placed, and a
"lapsed" hold is one placed two hours ago.
"""

import asyncio
import logging
import threading
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.application.ledger.balances import RebuildBalancesHandler
from app.application.ledger.maintenance.expire_reservations import run_reservation_sweep
from app.application.ledger.post_journal import (
    PostingVerdict,
    PostJournalCommand,
    PostJournalHandler,
)
from app.application.ledger.queries import GetBalanceHandler
from app.application.ledger.reservations import (
    CaptureReservationCommand,
    CaptureReservationHandler,
    ExpireReservationsHandler,
    ReleaseReservationHandler,
    ReservationResult,
    ReserveFundsCommand,
    ReserveFundsHandler,
    capture_operation_id,
)
from app.domain.ledger import (
    AccountNotProvisionedError,
    AccountReference,
    CaptureExceedsHoldError,
    Direction,
    InsufficientAvailableBalanceError,
    InvalidCaptureEntryError,
    InvalidReservationError,
    OperationId,
    OperationRequestMismatchError,
    Reservation,
    ReservationChange,
    ReservationNotActiveError,
    ReservationNotFoundError,
    ReservationStatus,
    UnbalancedJournalError,
)
from tests.support.ledger import ALICE, BOB, CASH, irr, line, operation, transfer_lines
from tests.unit.application.fakes import InMemoryUnitOfWork, World

NOW = datetime.now(UTC)
AN_HOUR_LATER = NOW + timedelta(hours=1)
IN_AN_HOUR = NOW + timedelta(hours=1)


def _uow(world: World) -> InMemoryUnitOfWork:
    return InMemoryUnitOfWork(world.store)


def _account(world: World, reference: AccountReference = ALICE):
    return world.store.accounts[reference]


def _state(world: World, reference: AccountReference = ALICE) -> tuple[int, int, int]:
    """(balance, reserved, available) of an account."""
    account = _account(world, reference)
    return account.balance.amount, account.reserved.amount, account.available_balance.amount


def _hold(
    world: World,
    amount: int = 300_000,
    *,
    operation_id: str | None = None,
    account: AccountReference = ALICE,
    expires_at: datetime | None = None,
    now: datetime = NOW,
    reason: str | None = None,
    reference: str | None = None,
) -> ReservationResult:
    command = ReserveFundsCommand(
        operation_id=OperationId(operation_id or f"hold-{uuid4()}"),
        account=account,
        amount=irr(amount),
        expires_at=expires_at or now + timedelta(hours=1),
        reason=reason,
        reference=reference,
    )
    return ReserveFundsHandler(_uow(world)).handle(command, now=now)


def _capture(world: World, reservation: Reservation, *lines, now: datetime = NOW):
    command = CaptureReservationCommand(reservation.reservation_id, lines)
    return CaptureReservationHandler(_uow(world)).handle(command, now=now)


def _release(world: World, reservation: Reservation, reason: str = "transfer cancelled", now: datetime = NOW):
    return ReleaseReservationHandler(_uow(world)).handle(reservation.reservation_id, reason=reason, now=now)


def _sweep(world: World, now: datetime) -> tuple[Reservation, ...]:
    return ExpireReservationsHandler(lambda: _uow(world)).handle(now=now)


def _post(world: World, *lines) -> PostingVerdict:
    return PostJournalHandler(_uow(world)).handle(PostJournalCommand(operation(), lines)).verdict


def _history(world: World, reservation: Reservation) -> list[ReservationChange]:
    return [change for change in world.store.history if change.reservation_id == reservation.reservation_id]


class TestPlacingAHold:
    def test_a_hold_reserves_funds_without_moving_the_balance(self, world: World) -> None:
        placed = _hold(world, 300_000, reason="card authorisation", reference="transfer-42")

        assert placed.replayed is False
        hold = placed.reservation
        assert (hold.account, hold.amount, hold.status) == (ALICE, irr(300_000), ReservationStatus.ACTIVE)
        assert (hold.expires_at, hold.reason, hold.reference) == (IN_AN_HOUR, "card authorisation", "transfer-42")
        assert _state(world) == (1_000_000, 300_000, 700_000)  # the balance is untouched

    def test_the_placement_is_recorded(self, world: World) -> None:
        placed = _hold(world, reason="card authorisation")

        (record,) = _history(world, placed.reservation)
        assert (record.from_status, record.to_status) == (None, ReservationStatus.ACTIVE)
        assert (record.changed_at, record.reason) == (NOW, "card authorisation")

    def test_a_retried_request_does_not_hold_the_funds_twice(self, world: World) -> None:
        first = _hold(world, 300_000, operation_id="transfer-42:hold")

        again = _hold(world, 300_000, operation_id="transfer-42:hold")

        assert again.replayed is True
        assert again.reservation == first.reservation
        assert _state(world) == (1_000_000, 300_000, 700_000)

    def test_a_replay_answers_with_the_hold_as_it_is_now(self, world: World) -> None:
        first = _hold(world, 300_000, operation_id="transfer-42:hold")
        _release(world, first.reservation)

        again = _hold(world, 300_000, operation_id="transfer-42:hold")

        assert again.replayed is True
        assert again.reservation.status is ReservationStatus.RELEASED
        assert _state(world) == (1_000_000, 0, 1_000_000)  # still nothing held

    def test_a_request_that_raced_another_with_the_same_key_answers_with_its_hold(
        self, world: World
    ) -> None:
        """Both requests pass the first check; the one that commits last
        learns about the winner's hold instead of placing a second one."""

        def concurrent_winner() -> None:
            winner = Reservation.place(
                account=ALICE,
                amount=irr(300_000),
                expires_at=IN_AN_HOUR,
                operation_id=OperationId("transfer-42:hold"),
                now=NOW,
            )
            world.store.reservations[winner.reservation_id] = winner
            world.store.accounts[ALICE] = _account(world).reserve(irr(300_000))

        world.store.before_commit = concurrent_winner

        result = _hold(world, 300_000, operation_id="transfer-42:hold")

        world.store.before_commit = None
        assert result.replayed is True
        assert result.reservation.operation_id == OperationId("transfer-42:hold")
        assert len(world.store.reservations) == 1
        assert _state(world) == (1_000_000, 300_000, 700_000)  # held once

    def test_the_same_operation_with_another_request_is_a_conflict(self, world: World) -> None:
        _hold(world, 300_000, operation_id="transfer-42:hold")

        with pytest.raises(OperationRequestMismatchError, match="different request"):
            _hold(world, 400_000, operation_id="transfer-42:hold")

    def test_a_hold_beyond_what_is_available_is_refused_and_leaves_nothing(self, world: World) -> None:
        with pytest.raises(InsufficientAvailableBalanceError) as refused:
            _hold(world, 1_000_001)

        assert (refused.value.available, refused.value.requested, refused.value.floor) == (
            1_000_000,
            1_000_001,
            0,
        )
        assert _state(world) == (1_000_000, 0, 1_000_000)
        assert world.store.reservations == {}  # a refusal is not a hold
        assert world.store.history == []

    def test_holds_on_one_account_add_up_to_what_is_available(self, world: World) -> None:
        _hold(world, 400_000)
        _hold(world, 600_000)

        assert _state(world) == (1_000_000, 1_000_000, 0)
        with pytest.raises(InsufficientAvailableBalanceError):
            _hold(world, 1)

    def test_a_hold_on_an_unknown_account_is_refused(self, world: World) -> None:
        with pytest.raises(AccountNotProvisionedError):
            _hold(world, account=AccountReference("990000000000000000"))

    def test_a_hold_must_expire_in_the_future(self, world: World) -> None:
        with pytest.raises(InvalidReservationError, match="expire in the future"):
            _hold(world, expires_at=NOW)
        assert _state(world) == (1_000_000, 0, 1_000_000)

    def test_an_expired_hold_stops_counting_before_a_new_one_is_checked(self, world: World) -> None:
        """Expiry is lazy: a hold reserves its funds until something ends it,
        and placing a new hold on the account ends the ones that lapsed."""
        lapsed = _hold(world, 800_000, now=NOW - timedelta(hours=2)).reservation

        later = NOW + timedelta(minutes=1)
        placed = _hold(world, 900_000, now=later)

        assert placed.replayed is False
        assert world.store.reservations[lapsed.reservation_id].status is ReservationStatus.EXPIRED
        assert _state(world) == (1_000_000, 900_000, 100_000)


class TestHeldMoneyCannotBeSpent:
    def test_a_posting_cannot_take_what_is_held(self, world: World) -> None:
        _hold(world, 800_000)

        verdict = _post(world, line(ALICE, Direction.DEBIT, 300_000), line(BOB, Direction.CREDIT, 300_000))

        assert verdict is PostingVerdict.INSUFFICIENT_FUNDS
        assert _state(world) == (1_000_000, 800_000, 200_000)  # refused means untouched

    def test_what_is_available_can_still_be_spent(self, world: World) -> None:
        _hold(world, 800_000)

        verdict = _post(world, line(ALICE, Direction.DEBIT, 200_000), line(BOB, Direction.CREDIT, 200_000))

        assert verdict is PostingVerdict.POSTED
        assert _state(world) == (800_000, 800_000, 0)

    def test_credits_are_never_blocked_by_holds(self, world: World) -> None:
        _hold(world, 1_000_000)

        verdict = _post(world, line(CASH, Direction.DEBIT, 500), line(ALICE, Direction.CREDIT, 500))

        assert verdict is PostingVerdict.POSTED
        assert _state(world) == (1_000_500, 1_000_000, 500)

    def test_a_posting_ends_the_holds_that_lapsed_first(self, world: World) -> None:
        lapsed = _hold(world, 800_000, now=NOW - timedelta(hours=2)).reservation

        verdict = _post(world, line(ALICE, Direction.DEBIT, 500_000), line(BOB, Direction.CREDIT, 500_000))

        assert verdict is PostingVerdict.POSTED  # all 1,000,000 was available again
        assert world.store.reservations[lapsed.reservation_id].status is ReservationStatus.EXPIRED
        assert _state(world) == (500_000, 0, 500_000)


class TestCapture:
    def test_capture_posts_the_entry_and_consumes_the_whole_hold(self, world: World) -> None:
        hold = _hold(world, 125_000).reservation
        before = world.posted()

        result = _capture(world, hold, *transfer_lines(amount=100_000, fee=25_000))

        assert result.verdict is PostingVerdict.POSTED
        assert result.replayed is False
        captured = result.reservation
        assert captured.status is ReservationStatus.CAPTURED
        assert (captured.captured_amount, captured.journal_entry_id) == (irr(125_000), result.journal_entry_id)
        assert world.store.entries[result.journal_entry_id].lines == transfer_lines(
            amount=100_000, fee=25_000
        )
        assert world.posted() == before + 1
        assert _state(world) == (875_000, 0, 875_000)  # the entry moved the balance; the hold is gone
        assert _state(world, BOB) == (100_000, 0, 100_000)

    def test_the_capture_is_recorded_with_its_posting_and_in_the_history(self, world: World) -> None:
        hold = _hold(world, 125_000).reservation

        result = _capture(world, hold, *transfer_lines(amount=100_000, fee=25_000))

        recorded = world.store.operations[capture_operation_id(hold.reservation_id)]
        assert recorded.is_posted and recorded.journal_entry_id == result.journal_entry_id
        history = _history(world, hold)
        assert [(change.from_status, change.to_status) for change in history] == [
            (None, ReservationStatus.ACTIVE),
            (ReservationStatus.ACTIVE, ReservationStatus.CAPTURED),
        ]
        assert history[1].reason == "captured 125000 of 125000"

    def test_a_partial_capture_takes_what_the_entry_takes_and_gives_the_rest_back(
        self, world: World
    ) -> None:
        hold = _hold(world, 500_000).reservation

        result = _capture(world, hold, line(ALICE, Direction.DEBIT, 300_000), line(BOB, Direction.CREDIT, 300_000))

        assert result.reservation.captured_amount == irr(300_000)
        assert result.reservation.amount == irr(500_000)  # the hold itself is history
        assert _state(world) == (700_000, 0, 700_000)  # the 200,000 not taken is available again

    def test_a_capture_may_not_take_more_than_was_held(self, world: World) -> None:
        hold = _hold(world, 500_000).reservation

        with pytest.raises(CaptureExceedsHoldError) as too_much:
            _capture(world, hold, line(ALICE, Direction.DEBIT, 500_001), line(BOB, Direction.CREDIT, 500_001))

        assert (too_much.value.requested, too_much.value.held) == (500_001, 500_000)
        assert world.store.reservations[hold.reservation_id].status is ReservationStatus.ACTIVE
        assert _state(world) == (1_000_000, 500_000, 500_000)  # refused: the hold is intact

    def test_a_capture_whose_entry_does_not_take_funds_from_the_account_is_refused(
        self, world: World
    ) -> None:
        hold = _hold(world, 500_000).reservation

        with pytest.raises(InvalidCaptureEntryError):
            _capture(world, hold, line(CASH, Direction.DEBIT, 100), line(ALICE, Direction.CREDIT, 100))

        assert _state(world) == (1_000_000, 500_000, 500_000)

    def test_a_capture_that_leaves_the_held_account_out_is_refused(self, world: World) -> None:
        hold = _hold(world, 500_000).reservation

        with pytest.raises(InvalidCaptureEntryError):
            _capture(world, hold, line(BOB, Direction.DEBIT, 100), line(CASH, Direction.CREDIT, 100))

        assert world.posted() == 0

    def test_a_capture_cannot_be_made_twice(self, world: World) -> None:
        hold = _hold(world, 125_000).reservation
        first = _capture(world, hold, *transfer_lines(amount=100_000, fee=25_000))

        again = _capture(world, hold, *transfer_lines(amount=100_000, fee=25_000))

        assert again.verdict is PostingVerdict.DUPLICATE
        assert again.replayed is True
        assert again.journal_entry_id == first.journal_entry_id
        assert world.posted() == 1
        assert _state(world) == (875_000, 0, 875_000)

    def test_a_retried_capture_with_another_entry_is_a_conflict(self, world: World) -> None:
        hold = _hold(world, 125_000).reservation
        _capture(world, hold, *transfer_lines(amount=100_000, fee=25_000))

        with pytest.raises(OperationRequestMismatchError, match="different request"):
            _capture(world, hold, *transfer_lines(amount=50_000, fee=25_000))

    def test_a_malformed_capture_records_nothing(self, world: World) -> None:
        hold = _hold(world, 500_000).reservation

        with pytest.raises(UnbalancedJournalError):
            _capture(world, hold, line(ALICE, Direction.DEBIT, 100), line(BOB, Direction.CREDIT, 90))

        assert world.store.reservations[hold.reservation_id].status is ReservationStatus.ACTIVE
        assert world.posted() == 0

    def test_another_account_in_the_entry_can_refuse_the_whole_capture(self, world: World) -> None:
        hold = _hold(world, 500_000).reservation

        with pytest.raises(AccountNotProvisionedError):
            _capture(
                world,
                hold,
                line(ALICE, Direction.DEBIT, 300_000),
                line(AccountReference("990000000000000000"), Direction.CREDIT, 300_000),
            )

        assert world.store.reservations[hold.reservation_id].status is ReservationStatus.ACTIVE
        assert _state(world) == (1_000_000, 500_000, 500_000)
        assert world.posted() == 0

    def test_a_released_hold_cannot_be_captured(self, world: World) -> None:
        hold = _hold(world, 500_000).reservation
        _release(world, hold)

        with pytest.raises(ReservationNotActiveError) as ended:
            _capture(world, hold, line(ALICE, Direction.DEBIT, 100), line(BOB, Direction.CREDIT, 100))

        assert ended.value.status == "RELEASED"
        assert _state(world) == (1_000_000, 0, 1_000_000)

    def test_an_expired_hold_cannot_be_captured_and_its_lapse_is_kept(self, world: World) -> None:
        """Nothing had touched the account since the hold lapsed: the capture
        itself ends the hold, keeps that expiry, and refuses."""
        hold = _hold(world, 800_000, now=NOW - timedelta(hours=2)).reservation

        with pytest.raises(ReservationNotActiveError) as ended:
            _capture(
                world,
                hold,
                line(ALICE, Direction.DEBIT, 100_000),
                line(BOB, Direction.CREDIT, 100_000),
                now=AN_HOUR_LATER,
            )

        assert ended.value.status == "EXPIRED"
        assert world.store.reservations[hold.reservation_id].status is ReservationStatus.EXPIRED
        assert _state(world) == (1_000_000, 0, 1_000_000)  # the funds were given back
        assert world.posted() == 0

    def test_capturing_one_hold_leaves_the_others_held(self, world: World) -> None:
        first = _hold(world, 300_000).reservation
        second = _hold(world, 700_000).reservation

        _capture(world, first, line(ALICE, Direction.DEBIT, 300_000), line(BOB, Direction.CREDIT, 300_000))

        assert _state(world) == (700_000, 700_000, 0)
        assert world.store.reservations[second.reservation_id].status is ReservationStatus.ACTIVE

    def test_an_unknown_hold_cannot_be_captured(self, world: World) -> None:
        command = CaptureReservationCommand(
            uuid4(), (line(ALICE, Direction.DEBIT, 1), line(BOB, Direction.CREDIT, 1))
        )

        with pytest.raises(ReservationNotFoundError):
            CaptureReservationHandler(_uow(world)).handle(command, now=NOW)

        assert world.posted() == 0


class TestRelease:
    def test_release_lifts_the_hold_and_moves_nothing(self, world: World) -> None:
        hold = _hold(world, 300_000).reservation

        released = _release(world, hold, reason="transfer cancelled")

        assert released.replayed is False
        assert released.reservation.status is ReservationStatus.RELEASED
        assert released.reservation.ended_at == NOW
        assert _state(world) == (1_000_000, 0, 1_000_000)
        assert world.posted() == 0  # releasing is not a posting
        (record,) = _history(world, hold)[1:]
        assert (record.from_status, record.to_status, record.reason) == (
            ReservationStatus.ACTIVE,
            ReservationStatus.RELEASED,
            "transfer cancelled",
        )

    def test_releasing_twice_answers_released_again(self, world: World) -> None:
        hold = _hold(world, 300_000).reservation
        _release(world, hold)

        again = _release(world, hold, reason="retry after a lost response")

        assert again.replayed is True
        assert again.reservation.status is ReservationStatus.RELEASED
        assert _state(world) == (1_000_000, 0, 1_000_000)
        assert len(_history(world, hold)) == 2  # one placement, one release

    def test_releasing_one_hold_leaves_the_others(self, world: World) -> None:
        first = _hold(world, 300_000).reservation
        _hold(world, 700_000)

        _release(world, first)

        assert _state(world) == (1_000_000, 700_000, 300_000)

    def test_a_captured_hold_cannot_be_released(self, world: World) -> None:
        hold = _hold(world, 300_000).reservation
        _capture(world, hold, line(ALICE, Direction.DEBIT, 300_000), line(BOB, Direction.CREDIT, 300_000))

        with pytest.raises(ReservationNotActiveError) as ended:
            _release(world, hold)

        assert ended.value.status == "CAPTURED"
        assert _state(world) == (700_000, 0, 700_000)  # the taken funds stay taken

    def test_an_expired_hold_cannot_be_released_but_its_lapse_is_kept(self, world: World) -> None:
        hold = _hold(world, 800_000, now=NOW - timedelta(hours=2)).reservation

        with pytest.raises(ReservationNotActiveError) as ended:
            _release(world, hold, now=AN_HOUR_LATER)

        assert ended.value.status == "EXPIRED"
        assert world.store.reservations[hold.reservation_id].status is ReservationStatus.EXPIRED
        assert _state(world) == (1_000_000, 0, 1_000_000)

    def test_a_release_must_say_why(self, world: World) -> None:
        hold = _hold(world, 300_000).reservation

        with pytest.raises(InvalidReservationError, match="must say why"):
            _release(world, hold, reason="   ")

        assert _state(world) == (1_000_000, 300_000, 700_000)

    def test_an_unknown_hold_cannot_be_released(self, world: World) -> None:
        with pytest.raises(ReservationNotFoundError):
            ReleaseReservationHandler(_uow(world)).handle(uuid4(), reason="nothing to release")


class TestExpirySweep:
    def test_the_sweep_ends_every_hold_whose_time_has_passed(self, world: World) -> None:
        # Placed first: placing a hold on Alice later would itself end the
        # lapsed one (lazy expiry), and this test is about the sweep.
        still_valid = _hold(world, 200_000).reservation  # placed now, valid for an hour
        lapsed = _hold(world, 300_000, now=NOW - timedelta(hours=2)).reservation
        _post(world, line(CASH, Direction.DEBIT, 500), line(BOB, Direction.CREDIT, 500))
        lapsed_elsewhere = _hold(world, 500, account=BOB, now=NOW - timedelta(hours=2)).reservation

        expired = _sweep(world, NOW + timedelta(minutes=30))

        assert {reservation.reservation_id for reservation in expired} == {
            lapsed.reservation_id,
            lapsed_elsewhere.reservation_id,
        }
        assert _state(world) == (1_000_000, 200_000, 800_000)
        assert _state(world, BOB) == (500, 0, 500)
        assert world.store.reservations[still_valid.reservation_id].status is ReservationStatus.ACTIVE
        lapsed_ids = {lapsed.reservation_id, lapsed_elsewhere.reservation_id}
        # Each lapsed hold has exactly two records: its placement and its expiry.
        records = [change for change in world.store.history if change.reservation_id in lapsed_ids]
        expiry_records = [change for change in records if change.to_status is ReservationStatus.EXPIRED]
        assert [change.reason for change in expiry_records] == ["reservation expired"] * 2
        assert len(records) == 4

    def test_the_sweep_changes_nothing_when_nothing_has_lapsed(self, world: World) -> None:
        _hold(world, 300_000)

        assert _sweep(world, NOW + timedelta(minutes=1)) == ()
        assert _state(world) == (1_000_000, 300_000, 700_000)
        assert len(world.store.history) == 1

    def test_a_hold_counts_until_its_expiry_and_lapses_at_it(self, world: World) -> None:
        hold = _hold(world, 300_000).reservation

        assert _sweep(world, IN_AN_HOUR - timedelta(microseconds=1)) == ()
        ended = _sweep(world, IN_AN_HOUR)

        assert [reservation.reservation_id for reservation in ended] == [hold.reservation_id]

    def test_one_failing_account_does_not_stop_the_sweep(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        _hold(world, 300_000, now=NOW - timedelta(hours=2))
        _post(world, line(CASH, Direction.DEBIT, 500), line(BOB, Direction.CREDIT, 500))
        _hold(world, 500, account=BOB, now=NOW - timedelta(hours=2))
        calls = []

        def failing_once() -> InMemoryUnitOfWork:
            calls.append(1)
            if len(calls) == 2:  # the transaction of the first account the sweep takes on
                raise RuntimeError("database connection lost")
            return _uow(world)

        with caplog.at_level(logging.ERROR, logger="app.application.ledger.maintenance.expire_reservations"):
            expired = ExpireReservationsHandler(failing_once).handle(now=AN_HOUR_LATER)

        assert len(expired) == 1  # the other account's hold was still ended
        (warning,) = [
            record for record in caplog.records if record.getMessage().startswith("expiring the holds")
        ]
        assert warning.getMessage() == "expiring the holds of an account failed; the sweep goes on"


def test_the_sweep_loop_runs_a_pass_every_interval_and_survives_a_failure(monkeypatch) -> None:
    passes, sleeps = [], []

    class Service:
        def handle(self) -> tuple:
            passes.append(1)
            if len(passes) == 2:
                raise RuntimeError("boom")
            return ()

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError()  # the application shuts down

    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_reservation_sweep(Service(), 5))

    assert sleeps == [5, 5, 5]  # one pass per interval, after each sleep
    assert len(passes) == 2  # the failing pass did not end the loop


def test_stopping_the_sweep_lets_the_pass_in_flight_finish() -> None:
    """The pass runs on a thread that cannot be interrupted, and it must not
    go on working after the application has disposed its engine: on
    shutdown the loop waits for it before it stops."""
    started, may_finish = threading.Event(), threading.Event()

    class SlowService:
        def handle(self) -> tuple:
            started.set()
            may_finish.wait(timeout=5)  # "still working" until the test says so
            return ()

    async def scenario() -> None:
        # An interval of zero makes the loop sleep no time at all: a pass
        # starts at once, and asyncio.sleep(0) still yields to the loop.
        loop = asyncio.create_task(run_reservation_sweep(SlowService(), 0))
        try:
            assert await asyncio.to_thread(started.wait, 5)  # a pass is in flight
            loop.cancel()  # the application shuts down
            for _ in range(40):
                await asyncio.sleep(0)  # give the cancellation every chance to land
            assert not loop.done(), "the loop stopped while its pass was still running"
            may_finish.set()
            with pytest.raises(asyncio.CancelledError):
                await loop  # now it stops
        finally:
            may_finish.set()  # never leave the pass's thread waiting

    asyncio.run(scenario())


class TestWhatTheBalanceReports:
    def test_the_balance_says_how_much_is_held_and_how_much_is_available(self, world: World) -> None:
        _hold(world, 300_000)

        balance = GetBalanceHandler(_uow(world)).handle(ALICE)

        assert (balance.balance, balance.reserved, balance.available_balance) == (1_000_000, 300_000, 700_000)


class TestRebuildOfTheReservedAmount:
    def test_a_drifted_reserved_amount_is_reported_and_repaired(self, world: World) -> None:
        from dataclasses import replace

        hold = _hold(world, 300_000).reservation
        world.store.accounts[ALICE] = replace(_account(world), reserved=irr(999_999))
        handler = RebuildBalancesHandler(_uow(world))

        (found,) = handler.discrepancies()

        assert (found.account, found.projected_reserved, found.per_reservations) == (ALICE, 999_999, 300_000)
        assert (found.projected, found.per_journal) == (1_000_000, 1_000_000)  # the balance agrees
        assert handler.rebuild() == (found,)
        assert _state(world) == (1_000_000, 300_000, 700_000)
        assert handler.discrepancies() == ()
        assert world.store.reservations[hold.reservation_id].status is ReservationStatus.ACTIVE
