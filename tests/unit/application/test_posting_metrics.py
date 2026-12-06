"""What the write use cases tell the counters of the postings they answer (in-memory ports).

An operation is told once, when its answer is final: the outcome was
committed, or it was read from the record of an earlier request. A request
refused before anything was recorded raises and tells nothing, and a read
tells nothing. What is told is the verdict the contract publishes — and a
request answered from the record of an earlier one is one ``DUPLICATE``,
never a second posting or a second refusal.

Every test starts from a world where Alice holds 1,000,000 and Bob nothing.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.application.ledger.commands.capture_reservation import (
    CaptureReservationCommand,
    CaptureReservationHandler,
)
from app.application.ledger.commands.post_adjustment import (
    PostAdjustmentCommand,
    PostAdjustmentHandler,
)
from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.commands.post_operation import (
    PostOperationCommand,
    PostOperationHandler,
)
from app.application.ledger.commands.reserve_funds import ReserveFundsCommand, ReserveFundsHandler
from app.application.ledger.commands.reverse_entry import ReverseEntryCommand, ReverseEntryHandler
from app.application.ledger.posting import PostingResult
from app.application.ledger.queries.get_operation import GetOperationHandler
from app.domain.ledger import (
    Direction,
    JournalEntry,
    OperationId,
    PostingOperation,
    RequestFingerprint,
    Reservation,
    TransferPosting,
    UnbalancedJournalError,
    apply_entry,
)
from tests.support.application_metrics import RecordingMetrics
from tests.support.ledger import ALICE, BOB, FEE, blocked, irr, line, operation, transfer_lines
from tests.unit.application.fakes import InMemoryUnitOfWork, World

JUSTIFICATION = {"reason": "sent twice", "requested_by": "transfer-service"}


def _post(
    world: World,
    metrics: RecordingMetrics | None,
    lines=None,
    operation_id: OperationId | None = None,
) -> PostingResult:
    return PostJournalHandler(InMemoryUnitOfWork(world.store), metrics=metrics).handle(
        PostJournalCommand(operation_id or operation(), lines or transfer_lines())
    )


def _hold(world: World, amount: int = 125_000) -> Reservation:
    command = ReserveFundsCommand(
        operation_id=OperationId(f"hold-{uuid4()}"),
        account=ALICE,
        amount=irr(amount),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    return ReserveFundsHandler(InMemoryUnitOfWork(world.store)).handle(command).reservation


def test_a_posting_is_told_by_its_outcome(world: World) -> None:
    told = RecordingMetrics()

    _post(world, told)

    assert told.outcomes == ["POSTED"]


def test_a_refusal_is_told_as_an_outcome_and_never_as_an_error(world: World) -> None:
    told = RecordingMetrics()
    world.store.accounts[BOB] = blocked(world.store.accounts[BOB])

    _post(world, told, transfer_lines(amount=10_000_000))  # beyond what Alice has
    _post(world, told)  # to an account that takes nothing

    assert told.outcomes == ["INSUFFICIENT_FUNDS", "ACCOUNT_INELIGIBLE"]


def test_a_request_answered_from_the_record_is_one_duplicate(world: World) -> None:
    told = RecordingMetrics()
    operation_id = operation()

    _post(world, told, operation_id=operation_id)
    _post(world, told, operation_id=operation_id)

    assert told.outcomes == ["POSTED", "DUPLICATE"]


def test_a_refused_operation_asked_about_again_is_not_refused_a_second_time(world: World) -> None:
    told = RecordingMetrics()
    operation_id = operation()
    too_big = transfer_lines(amount=10_000_000)

    _post(world, told, too_big, operation_id=operation_id)
    _post(world, told, too_big, operation_id=operation_id)

    assert told.outcomes == ["INSUFFICIENT_FUNDS", "DUPLICATE"]


def test_a_request_refused_before_anything_was_recorded_tells_nothing(world: World) -> None:
    told = RecordingMetrics()

    with pytest.raises(UnbalancedJournalError):
        _post(world, told, (line(ALICE, Direction.DEBIT, 100), line(BOB, Direction.CREDIT, 50)))

    assert told.outcomes == []


def test_the_loser_of_a_race_is_told_as_answered_from_the_record(world: World) -> None:
    told = RecordingMetrics()
    command = PostJournalCommand(operation(), transfer_lines())
    winner_entry = JournalEntry.post(command.operation_id, command.lines, entry_id=uuid4())

    def concurrent_winner() -> None:
        for account in apply_entry(winner_entry, world.store.accounts.values()).accounts:
            world.store.accounts[account.reference] = account
        world.store.entries[winner_entry.entry_id] = winner_entry
        world.store.operations[command.operation_id] = PostingOperation.posted(
            command.operation_id, RequestFingerprint.of(command.lines), winner_entry.entry_id
        )

    world.store.before_commit = concurrent_winner
    try:
        result = PostJournalHandler(InMemoryUnitOfWork(world.store), metrics=told).handle(command)
    finally:
        world.store.before_commit = None

    assert result.verdict.value == "DUPLICATE"
    assert told.outcomes == ["DUPLICATE"]


def test_a_reversal_and_an_adjustment_are_told_like_a_posting(world: World) -> None:
    told = RecordingMetrics()
    def uow() -> InMemoryUnitOfWork:
        return InMemoryUnitOfWork(world.store)

    reverse = ReverseEntryHandler(uow(), metrics=told)
    adjust = PostAdjustmentHandler(uow(), metrics=told)

    reversed_entry = _post(world, told).operation_id
    assert reverse.handle(
        ReverseEntryCommand(operation(), reversed_entry, **JUSTIFICATION)
    ).verdict.value == "POSTED"
    adjusted_entry = _post(world, told).operation_id
    assert adjust.handle(
        PostAdjustmentCommand(
            operation(),
            adjusted_entry,
            (line(FEE, Direction.DEBIT, 10), line(BOB, Direction.CREDIT, 10)),
            **JUSTIFICATION,
        )
    ).verdict.value == "POSTED"

    assert told.outcomes == ["POSTED"] * 4


def test_a_capture_is_told_like_a_posting(world: World) -> None:
    told = RecordingMetrics()
    hold = _hold(world)
    command = CaptureReservationCommand(hold.reservation_id, transfer_lines(amount=100_000, fee=25_000))
    capture = CaptureReservationHandler(InMemoryUnitOfWork(world.store), metrics=told)

    assert capture.handle(command).verdict.value == "POSTED"
    assert capture.handle(command).verdict.value == "DUPLICATE"

    assert told.outcomes == ["POSTED", "DUPLICATE"]


def test_asking_what_was_recorded_tells_nothing(world: World) -> None:
    told = RecordingMetrics()
    operation_id = operation()
    def uow() -> InMemoryUnitOfWork:
        return InMemoryUnitOfWork(world.store)

    PostOperationHandler(uow(), metrics=told).handle(
        PostOperationCommand(operation_id, TransferPosting(ALICE, BOB, irr(1_000), irr(0)))
    )

    found = GetOperationHandler(uow()).handle(operation_id)

    assert found.verdict.value == "DUPLICATE"  # the word a repeated request gets
    assert told.outcomes == ["POSTED"]


def test_with_no_counters_given_nothing_is_counted_and_nothing_fails(world: World) -> None:
    result = _post(world, None)

    assert result.verdict.value == "POSTED"
