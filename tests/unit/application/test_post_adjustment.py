"""PostAdjustmentHandler — the controlled correction of a posted entry (in-memory ports).

The PostgreSQL-backed guarantees are covered by the integration suite;
these tests pin the use case's own logic: what an adjustment writes, how
it answers a repeated request, and what it refuses.

Every test starts from a world where Alice holds 1,000,000 and nothing is
reserved. The entry every test corrects is Alice paying Bob 100 and a fee
of 25; "waiving the fee" is giving Alice the 25 back out of fee income.
"""

import datetime as clock
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.ledger.commands.post_adjustment import (
    PostAdjustmentCommand,
    PostAdjustmentHandler,
)
from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.commands.reverse_entry import ReverseEntryCommand, ReverseEntryHandler
from app.application.ledger.posting import PostingResult, PostingVerdict
from app.domain.ledger import (
    AdjustmentOfReversalError,
    AdjustmentOutsideOriginalError,
    CorrectionReasonRequiredError,
    Direction,
    EntryAlreadyReversedError,
    OperationId,
    OperationRequestMismatchError,
    UnbalancedJournalError,
    UnknownOperationError,
)
from tests.support.ledger import ALICE, BOB, CASH, FEE, line, operation, transfer_lines
from tests.unit.application.fakes import InMemoryUnitOfWork, World

JUSTIFICATION = {"reason": "the fee was waived", "requested_by": "back-office"}


def _uow(world: World) -> InMemoryUnitOfWork:
    return InMemoryUnitOfWork(world.store)


def _post(world: World, lines=None) -> PostingResult:
    return PostJournalHandler(_uow(world)).handle(PostJournalCommand(operation(), lines or transfer_lines()))


def _waive_the_fee() -> tuple:
    return line(ALICE, Direction.CREDIT, 25), line(FEE, Direction.DEBIT, 25)


def _adjust(world: World, original: PostingResult, *lines, **overrides) -> PostingResult:
    command = PostAdjustmentCommand(
        adjusts_operation_id=original.operation_id,
        lines=lines or _waive_the_fee(),
        **{"operation_id": operation(), **JUSTIFICATION, **overrides},
    )
    return PostAdjustmentHandler(_uow(world)).handle(command)


def _reverse(world: World, original: PostingResult, *, operation_id: OperationId | None = None) -> PostingResult:
    command = ReverseEntryCommand(
        operation_id or operation(),
        original.operation_id,
        reason="sent twice",
        requested_by="transfer-service",
    )
    return ReverseEntryHandler(_uow(world)).handle(command)


def _balance(world: World, reference) -> int:
    return world.store.accounts[reference].balance.amount


def _movements(entry) -> list[tuple]:
    return [(line.account, line.direction, line.amount.amount) for line in entry.lines]


class TestWhatAnAdjustmentWrites:
    def test_it_posts_its_lines_as_a_new_entry_that_names_the_original(self, world: World) -> None:
        original = _post(world)
        adjustment_id = OperationId(f"{uuid4()}:adjust")

        result = _adjust(world, original, *_waive_the_fee(), operation_id=adjustment_id)

        assert (result.verdict, result.replayed, result.operation_id) == (
            PostingVerdict.POSTED,
            False,
            adjustment_id,
        )
        adjustment = world.store.entries[result.journal_entry_id]
        assert _movements(adjustment) == _movements(_entry_of(world, adjustment_id))
        assert adjustment.adjusts_entry_id == original.journal_entry_id
        assert (adjustment.reason, adjustment.requested_by) == ("the fee was waived", "back-office")
        assert world.posted() == 2

    def test_it_moves_the_balances_and_leaves_the_original_as_it_was(self, world: World) -> None:
        original = _post(world)
        posted = world.store.entries[original.journal_entry_id]
        before = (_movements(posted), posted.posted_at, posted.is_adjustment)

        _adjust(world, original)

        assert (_balance(world, ALICE), _balance(world, BOB), _balance(world, FEE)) == (999_900, 100, 0)
        assert (_movements(posted), posted.posted_at, posted.is_adjustment) == before

    def test_the_outcome_is_recorded_under_its_own_operation_id(self, world: World) -> None:
        original = _post(world)

        result = _adjust(world, original)

        recorded = world.store.operations[result.operation_id]
        assert recorded.is_posted
        assert recorded.journal_entry_id == result.journal_entry_id


def _entry_of(world: World, operation_id: OperationId):
    return next(entry for entry in world.store.entries.values() if entry.operation_id == operation_id)


class TestARepeatedRequest:
    def test_a_retried_adjustment_answers_with_the_recorded_outcome(self, world: World) -> None:
        original = _post(world)
        command = PostAdjustmentCommand(operation(), original.operation_id, _waive_the_fee(), **JUSTIFICATION)
        first = PostAdjustmentHandler(_uow(world)).handle(command)

        second = PostAdjustmentHandler(_uow(world)).handle(command)

        assert (second.verdict, second.replayed) == (PostingVerdict.DUPLICATE, True)
        assert second.journal_entry_id == first.journal_entry_id
        assert _balance(world, ALICE) == 999_900
        assert world.posted() == 2

    def test_the_line_order_does_not_change_the_request(self, world: World) -> None:
        original = _post(world)
        command = PostAdjustmentCommand(operation(), original.operation_id, _waive_the_fee(), **JUSTIFICATION)
        first = PostAdjustmentHandler(_uow(world)).handle(command)

        again = PostAdjustmentHandler(_uow(world)).handle(
            PostAdjustmentCommand(
                command.operation_id, original.operation_id, tuple(reversed(command.lines)), **JUSTIFICATION
            )
        )

        assert (again.verdict, again.replayed) == (PostingVerdict.DUPLICATE, True)
        assert again.journal_entry_id == first.journal_entry_id
        assert world.posted() == 2

    @pytest.mark.parametrize("other_request", ["another target", "other lines"])
    def test_the_same_operation_id_with_another_request_is_a_conflict(
        self, world: World, other_request
    ) -> None:
        original = _post(world)
        command = PostAdjustmentCommand(operation(), original.operation_id, _waive_the_fee(), **JUSTIFICATION)
        PostAdjustmentHandler(_uow(world)).handle(command)
        target, lines = original, _waive_the_fee()
        if other_request == "another target":
            target = _post(world, (line(CASH, Direction.DEBIT, 10), line(ALICE, Direction.CREDIT, 10)))
        else:
            lines = (line(ALICE, Direction.CREDIT, 20), line(FEE, Direction.DEBIT, 20))
        before = _balance(world, ALICE)

        with pytest.raises(OperationRequestMismatchError, match="different request"):
            PostAdjustmentHandler(_uow(world)).handle(
                PostAdjustmentCommand(
                    command.operation_id, target.operation_id, lines, **JUSTIFICATION
                )
            )

        assert _balance(world, ALICE) == before  # the other request posted nothing


class TestWhatIsRefusedBeforeAnythingIsRecorded:
    def test_an_adjustment_may_only_touch_the_accounts_of_the_original(self, world: World) -> None:
        original = _post(world)
        adjustment_id = operation()

        with pytest.raises(AdjustmentOutsideOriginalError) as exc_info:
            _adjust(
                world,
                original,
                line(ALICE, Direction.CREDIT, 10),
                line(CASH, Direction.DEBIT, 10),
                operation_id=adjustment_id,
            )

        assert exc_info.value.accounts == [str(CASH)]
        assert adjustment_id not in world.store.operations
        assert _balance(world, ALICE) == 999_875

    def test_an_unknown_operation_cannot_be_adjusted(self, world: World) -> None:
        with pytest.raises(UnknownOperationError, match="'nope:1' is unknown"):
            _adjust(world, PostingResult(PostingVerdict.POSTED, OperationId("nope:1"), None, None, False))

        assert world.posted() == 0

    def test_a_reversal_cannot_be_adjusted(self, world: World) -> None:
        reversal = _reverse(world, _post(world))

        with pytest.raises(AdjustmentOfReversalError):
            _adjust(world, reversal)

        assert world.posted() == 2

    def test_an_entry_that_was_reversed_cannot_be_adjusted(self, world: World) -> None:
        original = _post(world)
        _reverse(world, original)

        with pytest.raises(EntryAlreadyReversedError):
            _adjust(world, original)

        assert world.posted() == 2

    def test_an_adjustment_that_lands_after_the_original_was_reversed_is_caught(
        self, world: World
    ) -> None:
        """Both corrections passed the first look-up; the row locks decide. The
        reversal committed while this adjustment waited for them."""
        original = _post(world)
        uow = _uow(world)
        get_locked = uow.accounts.get_locked

        def reversal_lands_first(references):
            assert _reverse(world, original).verdict is PostingVerdict.POSTED
            return get_locked(references)

        uow.accounts.get_locked = reversal_lands_first

        with pytest.raises(EntryAlreadyReversedError):
            PostAdjustmentHandler(uow).handle(
                PostAdjustmentCommand(operation(), original.operation_id, _waive_the_fee(), **JUSTIFICATION)
            )

        assert (_balance(world, ALICE), _balance(world, FEE)) == (1_000_000, 0)
        assert world.posted() == 2

    def test_an_operation_id_recorded_by_a_reversal_is_a_conflict_not_a_posting(
        self, world: World
    ) -> None:
        """The same id reached the ledger as a reversal too, and the reversal
        was recorded while this adjustment waited for the locks: the id is
        taken by another request."""
        original = _post(world)
        adjustment_id = operation()
        uow = _uow(world)
        get_locked = uow.accounts.get_locked

        def reversal_is_recorded_under_the_same_id(references):
            _reverse(world, original, operation_id=adjustment_id)
            return get_locked(references)

        uow.accounts.get_locked = reversal_is_recorded_under_the_same_id

        with pytest.raises(OperationRequestMismatchError, match="different request"):
            PostAdjustmentHandler(uow).handle(
                PostAdjustmentCommand(
                    adjustment_id, original.operation_id, _waive_the_fee(), **JUSTIFICATION
                )
            )

        assert _balance(world, ALICE) == 1_000_000  # only the reversal moved anything
        assert world.posted() == 2

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_an_adjustment_without_a_reason_is_not_recorded(self, world: World, blank) -> None:
        original = _post(world)
        adjustment_id = operation()

        with pytest.raises(CorrectionReasonRequiredError):
            _adjust(world, original, *_waive_the_fee(), reason=blank, operation_id=adjustment_id)

        assert adjustment_id not in world.store.operations

    def test_a_malformed_adjustment_is_not_recorded(self, world: World) -> None:
        original = _post(world)
        adjustment_id = operation()

        with pytest.raises(UnbalancedJournalError):
            _adjust(
                world,
                original,
                line(ALICE, Direction.CREDIT, 25),
                line(FEE, Direction.DEBIT, 20),
                operation_id=adjustment_id,
            )

        assert adjustment_id not in world.store.operations


class TestWhatTheAccountsAllow:
    def test_an_adjustment_the_accounts_refuse_is_recorded_like_any_posting(self, world: World) -> None:
        original = _post(world)

        result = _adjust(
            world, original, line(ALICE, Direction.DEBIT, 5_000_000), line(BOB, Direction.CREDIT, 5_000_000)
        )

        assert result.verdict is PostingVerdict.INSUFFICIENT_FUNDS
        assert (result.replayed, result.journal_entry_id) == (False, None)
        assert _balance(world, ALICE) == 999_875  # nothing moved
        assert world.posted() == 1


def test_the_adjustment_is_stamped_once_the_account_locks_are_held(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Like any posting, the adjustment carries the moment it was applied."""
    from app.application.ledger.commands import post_adjustment

    original = _post(world)
    applied_at = clock.datetime(2026, 1, 1, 12, 0, 5, tzinfo=clock.UTC)
    locks_held = False

    def now(tz):
        assert locks_held, "the adjustment was stamped before the account locks were held"
        return applied_at

    monkeypatch.setattr(post_adjustment, "datetime", SimpleNamespace(now=now))
    uow = _uow(world)
    get_locked = uow.accounts.get_locked

    def get_locked_and_note(references):
        nonlocal locks_held
        locked = get_locked(references)
        locks_held = True
        return locked

    uow.accounts.get_locked = get_locked_and_note

    result = PostAdjustmentHandler(uow).handle(
        PostAdjustmentCommand(operation(), original.operation_id, _waive_the_fee(), **JUSTIFICATION)
    )

    assert world.store.entries[result.journal_entry_id].posted_at == applied_at
