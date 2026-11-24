"""Reservations against real PostgreSQL: the guarantees only the database gives.

The unit tests pin the use cases' logic against in-memory ports. These pin
what makes holds SAFE under genuine parallelism and against application
bugs:

- an account's available balance is never over-committed: holds and
  postings on one account are serialised by its row lock, so
  ``balance - reserved`` can never fall below zero however many requests
  race;
- a hold ends exactly once, however it is raced (a capture against a
  release, many captures at once);
- one operation id places exactly one hold, however many requests race;
- the database itself refuses what the application should never write:
  CHECK constraints, the triggers, and foreign keys checked at COMMIT.

Every world starts with every account at zero and Alice funded through the
journal with 1,000. A hold lasts an hour; a LAPSED hold is one placed two
hours ago.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.application.ledger.balances import RebuildBalancesHandler
from app.application.ledger.post_journal import (
    PostingVerdict,
    PostJournalCommand,
    PostJournalHandler,
)
from app.application.ledger.queries import GetReservationHandler
from app.application.ledger.reservations import (
    CaptureReservationCommand,
    CaptureReservationHandler,
    ExpireReservationsHandler,
    ReleaseReservationHandler,
    ReservationResult,
    ReserveFundsCommand,
    ReserveFundsHandler,
)
from app.domain.ledger import (
    Direction,
    InsufficientAvailableBalanceError,
    Money,
    OperationId,
    OperationRequestMismatchError,
    ReservationNotActiveError,
    ReservationStatus,
)
from app.domain.ledger.currency import Currency
from tests.support.database import count
from tests.support.ledger import ALICE, BOB, CASH, line, operation
from tests.support.world import open_world

THREADS = 10
NOW = datetime.now(UTC)
TWO_HOURS_AGO = NOW - timedelta(hours=2)
#: Ends the lapsed holds, leaves the ones placed now (they last an hour).
SWEEP_AT = NOW + timedelta(minutes=30)


def _parallel(jobs: list) -> list:
    """Run the jobs on one thread each, released together; each result is the
    job's return value or the exception it raised (never hidden)."""
    gate = threading.Barrier(len(jobs))

    def run(job):
        gate.wait(timeout=30)  # every thread reaches its unit of work at once
        try:
            return job()
        except Exception as error:  # noqa: BLE001 - handed to the test
            return error

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(run, jobs))


def _funded(uow_factory, amount: int = 1_000) -> None:
    open_world(uow_factory, {})
    _post(uow_factory, line(CASH, Direction.DEBIT, amount), line(ALICE, Direction.CREDIT, amount))


def _post(uow_factory, *lines):
    return PostJournalHandler(uow_factory()).handle(PostJournalCommand(operation(), lines))


def _withdraw(uow_factory, amount: int) -> PostingVerdict:
    result = _post(uow_factory, line(ALICE, Direction.DEBIT, amount), line(BOB, Direction.CREDIT, amount))
    return result.verdict


def _place(
    uow_factory, amount: int, *, operation_id: str | None = None, now: datetime = NOW
) -> ReservationResult:
    command = ReserveFundsCommand(
        operation_id=OperationId(operation_id or f"hold-{uuid4()}"),
        account=ALICE,
        amount=Money(amount, Currency.IRR),
        expires_at=now + timedelta(hours=1),
    )
    return ReserveFundsHandler(uow_factory()).handle(command, now=now)


def _release(uow_factory, hold) -> ReservationResult:
    return ReleaseReservationHandler(uow_factory()).handle(
        hold.reservation_id, reason="transfer cancelled"
    )


def _capture(uow_factory, hold, amount: int = 100):
    return CaptureReservationHandler(uow_factory()).handle(
        CaptureReservationCommand(
            hold.reservation_id,
            (line(ALICE, Direction.DEBIT, amount), line(BOB, Direction.CREDIT, amount)),
        )
    )


def _sweep(uow_factory, now: datetime = SWEEP_AT) -> tuple:
    return ExpireReservationsHandler(uow_factory).handle(now=now)


def _state(engine, account=ALICE) -> tuple[int, int]:
    """(balance, reserved) as stored."""
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT balance, reserved FROM ledger_accounts WHERE reference = :reference"),
            {"reference": str(account)},
        ).one()
    return int(row.balance), int(row.reserved)


def _held(engine, account=ALICE) -> int:
    """What the account's ACTIVE holds add up to."""
    with engine.connect() as connection:
        return int(
            connection.execute(
                text(
                    "SELECT coalesce(sum(amount), 0) FROM reservations"
                    " WHERE account_reference = :reference AND status = 'ACTIVE'"
                ),
                {"reference": str(account)},
            ).scalar_one()
        )


def _statuses(engine, account=ALICE) -> list[str]:
    with engine.connect() as connection:
        return [
            str(status)
            for status in connection.execute(
                text("SELECT status FROM reservations WHERE account_reference = :reference"),
                {"reference": str(account)},
            ).scalars()
        ]


class TestWhatTheDatabaseKeeps:
    def test_a_hold_round_trips_exactly(self, uow_factory, engine) -> None:
        _funded(uow_factory)
        placed = _place(uow_factory, 300).reservation

        # The database keeps microseconds: the hold that comes back is the
        # hold that went in, to the microsecond.
        read = GetReservationHandler(uow_factory()).handle(placed.reservation_id)

        assert read == placed
        assert placed.expires_at == placed.created_at + timedelta(hours=1)
        assert read.expires_at == placed.expires_at
        assert _state(engine) == (1_000, 300)
        with engine.connect() as connection:
            history = connection.execute(
                text(
                    "SELECT from_status, to_status, amount, changed_at, reason"
                    " FROM reservation_status_history WHERE reservation_id = :id"
                ),
                {"id": placed.reservation_id},
            ).all()
        assert history == [(None, "ACTIVE", 300, placed.created_at, None)]

    @pytest.mark.parametrize("how_it_ends", ["capture", "release", "expiry"])
    def test_how_a_hold_ended_is_kept_with_it(self, uow_factory, engine, how_it_ends) -> None:
        _funded(uow_factory)
        placed_at = NOW - timedelta(hours=2) if how_it_ends == "expiry" else NOW
        hold = _place(uow_factory, 300, now=placed_at).reservation

        if how_it_ends == "capture":
            result = _capture(uow_factory, hold, amount=200)
            ended = result.reservation
            assert ended.status is ReservationStatus.CAPTURED
            assert (ended.captured_amount, ended.journal_entry_id) == (Money(200, Currency.IRR), result.journal_entry_id)
        elif how_it_ends == "release":
            ended = _release(uow_factory, hold).reservation
            assert ended.status is ReservationStatus.RELEASED
        else:
            (ended,) = _sweep(uow_factory)
            assert ended.status is ReservationStatus.EXPIRED

        assert GetReservationHandler(uow_factory()).handle(ended.reservation_id) == ended
        with engine.connect() as connection:
            history = connection.execute(
                text(
                    "SELECT from_status, to_status, changed_at FROM reservation_status_history"
                    " WHERE reservation_id = :id ORDER BY changed_at, from_status NULLS FIRST"
                ),
                {"id": ended.reservation_id},
            ).all()
        assert [(row[0], row[1]) for row in history] == [(None, "ACTIVE"), ("ACTIVE", ended.status.value)]
        assert history[1][2] == ended.ended_at


class TestAvailableBalanceUnderConcurrency:
    @pytest.mark.parametrize("attempt", range(4))
    def test_holds_that_fit_exactly_all_succeed(self, uow_factory, engine, attempt) -> None:
        _funded(uow_factory)

        results = _parallel([lambda: _place(uow_factory, 100) for _ in range(THREADS)])

        assert all(isinstance(result, ReservationResult) for result in results), results
        assert _state(engine) == (1_000, 1_000)  # all of it held, none of it twice
        assert _statuses(engine) == ["ACTIVE"] * THREADS

    @pytest.mark.parametrize("attempt", range(4))
    def test_holds_never_reserve_more_than_the_balance(self, uow_factory, engine, attempt) -> None:
        """Ten requests for 300 against 1,000: exactly three can be honoured."""
        _funded(uow_factory)

        results = _parallel([lambda: _place(uow_factory, 300) for _ in range(THREADS)])

        placed = [result for result in results if isinstance(result, ReservationResult)]
        refused = [result for result in results if isinstance(result, Exception)]
        assert all(isinstance(error, InsufficientAvailableBalanceError) for error in refused), refused
        assert len(placed) == 3 and len(refused) == THREADS - 3
        assert _state(engine) == (1_000, 900)
        assert _statuses(engine) == ["ACTIVE"] * 3

    @pytest.mark.parametrize("attempt", range(4))
    def test_holds_and_postings_racing_never_over_commit_the_balance(
        self, uow_factory, engine, attempt
    ) -> None:
        """Each request, a hold or a withdrawal, takes 100 of the 1,000 there
        is. However they interleave, exactly ten can be honoured and the
        available balance never goes below zero."""
        _funded(uow_factory)
        jobs = [
            (lambda: _place(uow_factory, 100)) if number % 2 == 0 else (lambda: _withdraw(uow_factory, 100))
            for number in range(12)
        ]

        results = _parallel(jobs)

        holds = [result for result in results if isinstance(result, ReservationResult)]
        withdrawals = [result for result in results if result is PostingVerdict.POSTED]
        refusals = [result for result in results if result not in holds and result != PostingVerdict.POSTED]
        assert all(
            error is PostingVerdict.INSUFFICIENT_FUNDS
            or isinstance(error, InsufficientAvailableBalanceError)
            for error in refusals
        ), refusals  # nothing failed for any other reason
        assert len(holds) + len(withdrawals) == THREADS  # 1,000 / 100
        balance, reserved = _state(engine)
        assert (balance, reserved) == (1_000 - 100 * len(withdrawals), 100 * len(holds))
        assert balance - reserved == 100 * (THREADS - len(holds) - len(withdrawals))
        assert reserved == _held(engine)

    @pytest.mark.parametrize("attempt", range(6))
    def test_a_capture_racing_a_release_ends_the_hold_exactly_once(
        self, uow_factory, engine, attempt
    ) -> None:
        _funded(uow_factory)
        hold = _place(uow_factory, 300).reservation

        capture, release = _parallel([lambda: _capture(uow_factory, hold), lambda: _release(uow_factory, hold)])

        winner = [result for result in (capture, release) if not isinstance(result, Exception)]
        loser = [result for result in (capture, release) if isinstance(result, Exception)]
        assert len(winner) == 1 and isinstance(loser[0], ReservationNotActiveError), (capture, release)
        balance, reserved = _state(engine)
        assert reserved == 0  # either way the hold is over
        if winner[0] is capture:  # the funds were taken, once
            assert balance == 900 and count(engine, "journal_entries") == 2  # funding + capture
        else:  # nothing moved
            assert balance == 1_000 and count(engine, "journal_entries") == 1  # the funding only

    def test_many_captures_at_once_post_the_entry_once(self, uow_factory, engine) -> None:
        _funded(uow_factory)
        hold = _place(uow_factory, 300).reservation

        results = _parallel([lambda: _capture(uow_factory, hold) for _ in range(THREADS)])

        assert all(result.verdict in (PostingVerdict.POSTED, PostingVerdict.DUPLICATE) for result in results), results
        assert [result.verdict for result in results].count(PostingVerdict.POSTED) == 1
        assert len({result.journal_entry_id for result in results}) == 1
        assert _state(engine) == (900, 0)

    def test_the_same_operation_id_places_exactly_one_hold_however_many_race(
        self, uow_factory, engine
    ) -> None:
        _funded(uow_factory)

        results = _parallel([lambda: _place(uow_factory, 300, operation_id="transfer-42:hold") for _ in range(THREADS)])

        assert all(isinstance(result, ReservationResult) for result in results), results
        assert len({result.reservation.reservation_id for result in results}) == 1
        assert [result.replayed for result in results].count(False) == 1
        assert _state(engine) == (1_000, 300)
        assert count(engine, "reservations") == 1

    def test_an_operation_id_used_for_two_different_holds_places_one_and_refuses_the_other(
        self, uow_factory, engine
    ) -> None:
        """No single account lock serialises these two requests, so the
        second one runs all the way to its commit. There the uniqueness of
        the operation id stops it: it is told its key was used for another
        request, and only the winner's hold exists."""
        _funded(uow_factory)
        _post(uow_factory, line(CASH, Direction.DEBIT, 500), line(BOB, Direction.CREDIT, 500))

        def place(account):
            command = ReserveFundsCommand(
                operation_id=OperationId("transfer-42:hold"),
                account=account,
                amount=Money(100, Currency.IRR),
                expires_at=NOW + timedelta(hours=1),
            )
            return ReserveFundsHandler(uow_factory()).handle(command)

        results = _parallel([lambda: place(ALICE), lambda: place(BOB)])

        placed = [result for result in results if isinstance(result, ReservationResult)]
        refused = [result for result in results if isinstance(result, Exception)]
        assert len(placed) == 1 and placed[0].replayed is False, results
        assert len(refused) == 1 and isinstance(refused[0], OperationRequestMismatchError), results
        assert count(engine, "reservations") == 1
        with engine.connect() as connection:
            holding = connection.execute(
                text("SELECT reference FROM ledger_accounts WHERE reserved > 0")
            ).scalars().all()
        assert holding == [str(placed[0].reservation.account)]  # once, on the winner's account

    def test_the_sweep_racing_holds_postings_and_releases_leaves_the_account_consistent(
        self, uow_factory, engine
    ) -> None:
        """Everything that can change an account's holds, all at once."""
        _funded(uow_factory)
        # The valid holds go first: placing a hold ends the account's lapsed
        # ones, and this test needs them still ACTIVE when the race starts.
        to_release = [_place(uow_factory, 100).reservation for _ in range(2)]
        lapsed = [_place(uow_factory, 50, now=TWO_HOURS_AGO).reservation for _ in range(4)]
        assert _state(engine) == (1_000, 400)  # 200 valid + 200 lapsed but not yet ended
        assert _statuses(engine) == ["ACTIVE"] * 6

        results = _parallel(
            [lambda: _sweep(uow_factory) for _ in range(5)]  # sweeps
            + [lambda: _place(uow_factory, 100) for _ in range(4)]  # new holds
            + [lambda: _withdraw(uow_factory, 50) for _ in range(4)]  # postings
            + [(lambda hold=hold: _release(uow_factory, hold)) for hold in to_release]
        )
        _sweeps, holds, withdrawals, releases = (
            results[0:5],
            results[5:9],
            results[9:13],
            results[13:15],
        )

        assert not [result for result in results if isinstance(result, Exception)], results
        assert all(isinstance(result, ReservationResult) for result in holds)
        assert withdrawals == [PostingVerdict.POSTED] * 4
        assert all(isinstance(result, ReservationResult) for result in releases)
        _sweep(uow_factory)  # settle whatever lapsed during the race

        balance, reserved = _state(engine)
        assert (balance, reserved) == (1_000 - 4 * 50, 4 * 100)
        assert reserved == _held(engine) == 400
        for hold in lapsed:
            assert GetReservationHandler(uow_factory()).handle(hold.reservation_id).status is (
                ReservationStatus.EXPIRED
            )
        assert RebuildBalancesHandler(uow_factory()).discrepancies() == ()


class TestExpiryInTheWritePaths:
    """A lapsed hold frees nothing until some transaction ENDS it: until
    then it still reserves its funds. Every write path ends the lapsed
    holds of the accounts it touches, before it checks what is available."""

    def test_a_posting_ends_the_lapsed_holds_of_its_accounts_first(self, uow_factory, engine) -> None:
        _funded(uow_factory)
        lapsed = _place(uow_factory, 800, now=TWO_HOURS_AGO).reservation
        assert _state(engine) == (1_000, 800)  # lapsed, and still reserving

        verdict = _withdraw(uow_factory, 500)  # more than the 200 left available

        assert verdict is PostingVerdict.POSTED
        read = GetReservationHandler(uow_factory()).handle(lapsed.reservation_id)
        assert read.status is ReservationStatus.EXPIRED
        assert _state(engine) == (500, 0)

    def test_a_new_hold_ends_the_lapsed_holds_of_the_account_first(self, uow_factory, engine) -> None:
        _funded(uow_factory)
        _place(uow_factory, 800, now=TWO_HOURS_AGO)

        placed = _place(uow_factory, 900)  # more than the 200 left available

        assert placed.replayed is False
        assert _statuses(engine) == ["EXPIRED", "ACTIVE"]
        assert _state(engine) == (1_000, 900)

    def test_a_posting_that_does_not_touch_the_account_leaves_its_lapsed_holds_alone(
        self, uow_factory, engine
    ) -> None:
        _funded(uow_factory)
        _place(uow_factory, 800, now=TWO_HOURS_AGO)

        _post(uow_factory, line(CASH, Direction.DEBIT, 10), line(BOB, Direction.CREDIT, 10))

        assert _statuses(engine) == ["ACTIVE"]  # only the sweep reaches a quiet account
        assert _state(engine) == (1_000, 800)
        _sweep(uow_factory)
        assert _state(engine) == (1_000, 0)
