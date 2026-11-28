"""ReverseEntryHandler — the full reversal of a posted entry (in-memory ports).

The PostgreSQL-backed guarantees (row locks under real parallelism, the
one-reversal-per-entry constraint, the immutability triggers) are covered
by the integration suite; these tests pin the use case's own logic: what
a reversal writes, how it answers a repeated request, and what it refuses.

Every test starts from a world where Alice holds 1,000,000 and nothing is
reserved. A "transfer" is Alice paying Bob 100 and a fee of 25.
"""

import datetime as clock
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.ledger.commands.post_adjustment import (
    PostAdjustmentCommand,
    PostAdjustmentHandler,
)
from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.commands.reserve_funds import ReserveFundsCommand, ReserveFundsHandler
from app.application.ledger.commands.reverse_entry import ReverseEntryCommand, ReverseEntryHandler
from app.application.ledger.maintenance.rebuild_balances import RebuildBalancesHandler
from app.application.ledger.posting import PostingResult, PostingVerdict
from app.domain.ledger import (
    CorrectionReasonRequiredError,
    CorrectionRequesterRequiredError,
    Direction,
    EntryAlreadyReversedError,
    EntryHasAdjustmentsError,
    JournalEntry,
    OperationId,
    OperationRequestMismatchError,
    PostingOperation,
    RequestFingerprint,
    ReservationStatus,
    ReversalOfReversalError,
    UnknownOperationError,
    apply_entry,
)
from tests.support.ledger import (
    ALICE,
    BOB,
    CASH,
    FEE,
    active,
    blocked,
    irr,
    line,
    operation,
    transfer_lines,
)
from tests.unit.application.fakes import InMemoryUnitOfWork, World

NOW = datetime.now(UTC)
JUSTIFICATION = {"reason": "sent twice", "requested_by": "transfer-service"}


def _uow(world: World) -> InMemoryUnitOfWork:
    return InMemoryUnitOfWork(world.store)


def _post(world: World, lines=None) -> PostingResult:
    return PostJournalHandler(_uow(world)).handle(PostJournalCommand(operation(), lines or transfer_lines()))


def _reverse(world: World, target: OperationId | PostingResult, **overrides) -> PostingResult:
    command = ReverseEntryCommand(
        target_operation_id=target if isinstance(target, OperationId) else target.operation_id,
        **{"operation_id": operation(), **JUSTIFICATION, **overrides},
    )
    return ReverseEntryHandler(_uow(world)).handle(command)


def _balance(world: World, reference) -> int:
    return world.store.accounts[reference].balance.amount


def _movements(entry: JournalEntry) -> list[tuple]:
    return [(line.account, line.direction, line.amount.amount) for line in entry.lines]


class TestWhatAReversalWrites:
    def test_it_undoes_the_posting_on_every_account(self, world: World) -> None:
        original = _post(world)

        result = _reverse(world, original)

        assert (result.verdict, result.replayed) == (PostingVerdict.POSTED, False)
        assert (_balance(world, ALICE), _balance(world, BOB), _balance(world, FEE)) == (1_000_000, 0, 0)
        assert world.posted() == 2  # the posting and its reversal

    def test_it_is_a_new_entry_that_mirrors_the_original_and_names_it(self, world: World) -> None:
        original = _post(world)
        reversal_id = OperationId(f"{uuid4()}:reverse")

        result = _reverse(world, original, operation_id=reversal_id)

        reversal = world.store.entries[result.journal_entry_id]
        assert reversal.operation_id == reversal_id
        assert reversal.reverses_entry_id == original.journal_entry_id
        assert (reversal.reason, reversal.requested_by) == ("sent twice", "transfer-service")
        assert _movements(reversal) == [
            (ALICE, Direction.CREDIT, 125),
            (BOB, Direction.DEBIT, 100),
            (FEE, Direction.DEBIT, 25),
        ]

    def test_the_original_entry_is_left_exactly_as_it_was(self, world: World) -> None:
        original = _post(world)
        posted = world.store.entries[original.journal_entry_id]
        before = (_movements(posted), posted.posted_at, posted.is_reversal)

        _reverse(world, original)

        assert (_movements(posted), posted.posted_at, posted.is_reversal) == before

    def test_the_outcome_is_recorded_under_the_reversal_own_operation_id(self, world: World) -> None:
        original = _post(world)
        reversal_id = OperationId("transfer-42:reverse")

        result = _reverse(world, original, operation_id=reversal_id)

        assert result.operation_id == reversal_id
        recorded = world.store.operations[reversal_id]
        assert recorded.is_posted
        assert recorded.journal_entry_id == result.journal_entry_id
        assert world.store.operations[original.operation_id].is_posted  # untouched

    def test_the_balances_still_agree_with_the_journal(self, world: World) -> None:
        original = _post(world)
        _reverse(world, original)

        assert RebuildBalancesHandler(_uow(world)).discrepancies() == ()


class TestARepeatedRequest:
    def test_a_retried_reversal_answers_with_the_recorded_outcome(self, world: World) -> None:
        original = _post(world)
        command = ReverseEntryCommand(operation(), original.operation_id, **JUSTIFICATION)
        first = ReverseEntryHandler(_uow(world)).handle(command)

        second = ReverseEntryHandler(_uow(world)).handle(command)

        assert (second.verdict, second.replayed) == (PostingVerdict.DUPLICATE, True)
        assert second.journal_entry_id == first.journal_entry_id
        assert _balance(world, ALICE) == 1_000_000
        assert world.posted() == 2  # reversed exactly once

    def test_the_justification_does_not_make_it_another_request(self, world: World) -> None:
        original = _post(world)
        reversal_id = operation()
        _reverse(world, original, operation_id=reversal_id)

        again = _reverse(world, original, operation_id=reversal_id, reason="typed again", requested_by="ops-9")

        assert again.verdict is PostingVerdict.DUPLICATE
        assert world.posted() == 2

    def test_the_same_operation_id_with_another_target_is_a_conflict(self, world: World) -> None:
        first_target, second_target = _post(world), _post(world, (line(CASH, Direction.DEBIT, 10), line(ALICE, Direction.CREDIT, 10)))
        reversal_id = operation()
        _reverse(world, first_target, operation_id=reversal_id)
        before = (_balance(world, CASH), _balance(world, ALICE))

        with pytest.raises(OperationRequestMismatchError, match="different request"):
            _reverse(world, second_target, operation_id=reversal_id)

        assert (_balance(world, CASH), _balance(world, ALICE)) == before  # the deposit still stands
        assert world.posted() == 3  # two postings and the first reversal only


class TestAnEntryIsReversedOnce:
    def test_a_second_reversal_under_another_operation_id_is_refused(self, world: World) -> None:
        original = _post(world)
        first_id = operation()
        first = _reverse(world, original, operation_id=first_id)
        recorded = len(world.store.operations)

        with pytest.raises(EntryAlreadyReversedError) as exc_info:
            _reverse(world, original)

        assert exc_info.value.reversal_entry_id == first.journal_entry_id
        assert exc_info.value.reversal_operation_id == str(first_id)
        assert _balance(world, ALICE) == 1_000_000
        assert world.posted() == 2
        assert len(world.store.operations) == recorded  # the refused attempt recorded nothing

    def test_a_reversal_that_lands_while_this_one_waits_for_the_locks_is_caught(
        self, world: World
    ) -> None:
        """Both reversals passed the first look-up; the row locks decide. This
        one waited for them while the other committed."""
        original = _post(world)
        uow = _uow(world)
        get_locked = uow.accounts.get_locked

        def rival_lands_first(references):
            rival = _reverse(world, original)  # committed by the other transaction
            assert rival.verdict is PostingVerdict.POSTED
            return get_locked(references)

        uow.accounts.get_locked = rival_lands_first
        command = ReverseEntryCommand(operation(), original.operation_id, **JUSTIFICATION)

        with pytest.raises(EntryAlreadyReversedError):
            ReverseEntryHandler(uow).handle(command)

        assert world.posted() == 2
        assert _balance(world, ALICE) == 1_000_000

    def test_a_refused_reversal_leaves_the_entry_reversible(self, world: World) -> None:
        """A refusal is recorded under ITS operation id; another attempt may succeed."""
        original = _post(world)
        world.store.accounts[BOB] = blocked(world.store.accounts[BOB])
        assert _reverse(world, original).verdict is PostingVerdict.ACCOUNT_INELIGIBLE

        world.store.accounts[BOB] = active(world.store.accounts[BOB])
        result = _reverse(world, original)

        assert result.verdict is PostingVerdict.POSTED
        assert _balance(world, BOB) == 0


class TestCorrectionsAreUndoneInReverseOrder:
    def test_an_entry_with_an_adjustment_of_its_own_is_not_reversed_yet(self, world: World) -> None:
        """Waiving the fee and then handing back the whole transfer would leave
        the bank paying the fee: the waiver must be reversed first."""
        original = _post(world)
        waiver = _waive_the_fee(world, original)

        with pytest.raises(EntryHasAdjustmentsError) as exc_info:
            _reverse(world, original)

        assert exc_info.value.adjustments == [str(waiver.operation_id)]
        assert (_balance(world, ALICE), _balance(world, FEE)) == (999_900, 0)  # nothing moved

    def test_once_its_adjustments_are_reversed_the_entry_can_be(self, world: World) -> None:
        original = _post(world)
        waiver = _waive_the_fee(world, original)
        assert _reverse(world, waiver).verdict is PostingVerdict.POSTED
        assert (_balance(world, ALICE), _balance(world, FEE)) == (999_875, 25)

        result = _reverse(world, original)

        assert result.verdict is PostingVerdict.POSTED
        assert (_balance(world, ALICE), _balance(world, BOB), _balance(world, FEE)) == (1_000_000, 0, 0)
        assert world.posted() == 4  # posting, waiver, and the two reversals

    def test_a_reversal_that_waits_while_an_adjustment_lands_is_refused(self, world: World) -> None:
        original = _post(world)
        uow = _uow(world)
        get_locked = uow.accounts.get_locked

        def adjustment_lands_first(references):
            assert _waive_the_fee(world, original).verdict is PostingVerdict.POSTED
            return get_locked(references)

        uow.accounts.get_locked = adjustment_lands_first
        command = ReverseEntryCommand(operation(), original.operation_id, **JUSTIFICATION)

        with pytest.raises(EntryHasAdjustmentsError):
            ReverseEntryHandler(uow).handle(command)

        assert (_balance(world, ALICE), _balance(world, FEE)) == (999_900, 0)
        assert world.posted() == 2


    def test_an_operation_id_taken_by_an_adjustment_is_a_conflict_not_a_refusal(
        self, world: World
    ) -> None:
        """The same id reached the ledger as an adjustment of the same entry,
        and that adjustment was recorded while this reversal waited for the
        locks: the id belongs to another request."""
        original = _post(world)
        reversal_id = operation()
        uow = _uow(world)
        get_locked = uow.accounts.get_locked

        def adjustment_is_recorded_under_the_same_id(references):
            _waive_the_fee(world, original, operation_id=reversal_id)
            return get_locked(references)

        uow.accounts.get_locked = adjustment_is_recorded_under_the_same_id
        command = ReverseEntryCommand(reversal_id, original.operation_id, **JUSTIFICATION)

        with pytest.raises(OperationRequestMismatchError, match="different request"):
            ReverseEntryHandler(uow).handle(command)

        assert (_balance(world, ALICE), _balance(world, FEE)) == (999_900, 0)  # the waiver only
        assert world.posted() == 2

    def test_a_retry_that_waited_out_its_own_first_attempt_is_a_duplicate(self, world: World) -> None:
        """The first attempt had not committed when the retry looked; it
        committed while the retry waited for the locks. The retry must answer
        "already done", not "already reversed by someone else"."""
        original = _post(world)
        uow = _uow(world)
        get_locked = uow.accounts.get_locked
        command = ReverseEntryCommand(operation(), original.operation_id, **JUSTIFICATION)

        def first_attempt_commits_while_this_one_waits(references):
            first = ReverseEntryHandler(_uow(world)).handle(command)
            assert first.verdict is PostingVerdict.POSTED
            return get_locked(references)

        uow.accounts.get_locked = first_attempt_commits_while_this_one_waits
        retry = ReverseEntryHandler(uow).handle(command)

        assert (retry.verdict, retry.replayed) == (PostingVerdict.DUPLICATE, True)
        assert world.posted() == 2  # reversed exactly once
        assert len(world.store.operations) == world.funding_entries + 2


def _waive_the_fee(
    world: World, original: PostingResult, *, operation_id: OperationId | None = None
) -> PostingResult:
    """Correct the transfer's fee: give Alice the 25 back out of fee income."""
    return PostAdjustmentHandler(_uow(world)).handle(
        PostAdjustmentCommand(
            operation_id or operation(),
            original.operation_id,
            (line(ALICE, Direction.CREDIT, 25), line(FEE, Direction.DEBIT, 25)),
            reason="the fee was waived",
            requested_by="back-office",
        )
    )


class TestWhatIsRefusedBeforeAnythingIsRecorded:
    def test_an_unknown_operation_cannot_be_reversed(self, world: World) -> None:
        with pytest.raises(UnknownOperationError, match="'nope:1' is unknown"):
            _reverse(world, OperationId("nope:1"))

        assert len(world.store.operations) == world.funding_entries

    def test_an_operation_that_was_refused_posted_nothing_to_reverse(self, world: World) -> None:
        refused = _post(world, transfer_lines(amount=10_000_000))

        with pytest.raises(UnknownOperationError, match="was refused \\(INSUFFICIENT_FUNDS\\)"):
            _reverse(world, refused)

        assert world.posted() == 0
        assert len(world.store.operations) == world.funding_entries + 1  # the refusal only

    def test_a_reversal_is_never_reversed(self, world: World) -> None:
        reversal = _reverse(world, _post(world))

        with pytest.raises(ReversalOfReversalError):
            _reverse(world, reversal)

        assert world.posted() == 2

    @pytest.mark.parametrize(
        ("field", "blank", "refusal"),
        [
            ("reason", "  ", CorrectionReasonRequiredError),
            ("reason", "", CorrectionReasonRequiredError),
            ("requested_by", "  ", CorrectionRequesterRequiredError),
        ],
    )
    def test_a_reversal_must_say_why_and_for_whom(self, world: World, field, blank, refusal) -> None:
        original = _post(world)
        reversal_id = operation()

        with pytest.raises(refusal):
            _reverse(world, original, operation_id=reversal_id, **{field: blank})

        assert reversal_id not in world.store.operations
        assert _balance(world, ALICE) == 999_875


class TestWhatTheAccountsAllow:
    def test_money_that_was_spent_cannot_be_taken_back(self, world: World) -> None:
        original = _post(world)  # Bob received 100
        _post(world, (line(BOB, Direction.DEBIT, 90), line(FEE, Direction.CREDIT, 90)))  # and spent 90

        result = _reverse(world, original)

        assert result.verdict is PostingVerdict.INSUFFICIENT_FUNDS
        assert (result.replayed, result.journal_entry_id) == (False, None)
        assert result.detail
        assert (_balance(world, ALICE), _balance(world, BOB), _balance(world, FEE)) == (999_875, 10, 115)
        assert world.posted() == 2  # the reversal was not written

    def test_a_refused_reversal_stays_refused_under_its_operation_id(self, world: World) -> None:
        original = _post(world)
        _post(world, (line(BOB, Direction.DEBIT, 90), line(FEE, Direction.CREDIT, 90)))
        command = ReverseEntryCommand(operation(), original.operation_id, **JUSTIFICATION)
        first = ReverseEntryHandler(_uow(world)).handle(command)

        again = ReverseEntryHandler(_uow(world)).handle(command)

        assert first.verdict is PostingVerdict.INSUFFICIENT_FUNDS

        assert (again.verdict, again.replayed) == (PostingVerdict.INSUFFICIENT_FUNDS, True)

    def test_a_blocked_account_refuses_the_whole_reversal(self, world: World) -> None:
        original = _post(world)
        world.store.accounts[FEE] = blocked(world.store.accounts[FEE])

        result = _reverse(world, original)

        assert result.verdict is PostingVerdict.ACCOUNT_INELIGIBLE
        assert (_balance(world, ALICE), _balance(world, BOB)) == (999_875, 100)  # no partial reversal

    def test_a_hold_that_is_still_active_blocks_the_reversal(self, world: World) -> None:
        original = _post(world)  # Bob received 100
        _hold_on_bob(world, 60, placed_at=NOW)  # Bob's 100 minus an active hold of 60: 40 available

        result = _reverse(world, original)

        assert result.verdict is PostingVerdict.INSUFFICIENT_FUNDS
        assert _balance(world, BOB) == 100

    def test_a_lapsed_hold_stops_counting_before_the_reversal_is_checked(self, world: World) -> None:
        original = _post(world)
        hold = _hold_on_bob(world, 60, placed_at=NOW - timedelta(hours=2)).reservation  # lapsed

        result = _reverse(world, original)

        assert result.verdict is PostingVerdict.POSTED
        assert _balance(world, BOB) == 0
        assert world.store.reservations[hold.reservation_id].status is ReservationStatus.EXPIRED


def _hold_on_bob(world: World, amount: int, *, placed_at: datetime):
    """A hold on Bob placed at ``placed_at`` for one hour."""
    return ReserveFundsHandler(_uow(world)).handle(
        ReserveFundsCommand(
            operation_id=OperationId(f"hold-{uuid4()}"),
            account=BOB,
            amount=irr(amount),
            expires_at=placed_at + timedelta(hours=1),
        ),
        now=placed_at,
    )


class TestTheMomentOfTheReversal:
    def test_it_is_stamped_once_the_account_locks_are_held(self, world: World, monkeypatch) -> None:
        """``posted_at`` orders a statement, so the reversal must carry the moment
        it was applied (under the account locks), like any posting."""
        from app.application.ledger.commands import reverse_entry

        original = _post(world)
        applied_at = clock.datetime(2026, 1, 1, 12, 0, 5, tzinfo=clock.UTC)
        locks_held = False

        def now(tz):
            assert locks_held, "the reversal was stamped before the account locks were held"
            return applied_at

        monkeypatch.setattr(reverse_entry, "datetime", SimpleNamespace(now=now))
        uow = _uow(world)
        get_locked = uow.accounts.get_locked

        def get_locked_and_note(references):
            nonlocal locks_held
            locked = get_locked(references)
            locks_held = True
            return locked

        uow.accounts.get_locked = get_locked_and_note

        result = ReverseEntryHandler(uow).handle(
            ReverseEntryCommand(operation(), original.operation_id, **JUSTIFICATION)
        )

        assert world.store.entries[result.journal_entry_id].posted_at == applied_at
        assert world.store.entries[original.journal_entry_id].posted_at != applied_at


class TestTheRaceForTheOperationId:
    def test_the_loser_replays_the_winner_outcome(self, world: World) -> None:
        original = _post(world)
        command = ReverseEntryCommand(operation(), original.operation_id, **JUSTIFICATION)
        mirrored = JournalEntry.reverse(
            world.store.entries[original.journal_entry_id],
            command.operation_id,
            reason=command.reason,
            requested_by=command.requested_by,
        )

        def concurrent_winner() -> None:
            for account in apply_entry(mirrored, world.store.accounts.values()).accounts:
                world.store.accounts[account.reference] = account
            world.store.entries[mirrored.entry_id] = mirrored
            world.store.operations[command.operation_id] = PostingOperation.posted(
                command.operation_id,
                RequestFingerprint.of_reversal(original.operation_id),
                mirrored.entry_id,
            )

        world.store.before_commit = concurrent_winner
        result = ReverseEntryHandler(_uow(world)).handle(command)

        assert result.verdict is PostingVerdict.DUPLICATE
        assert result.journal_entry_id == mirrored.entry_id
        assert _balance(world, ALICE) == 1_000_000  # reversed exactly once
        assert world.posted() == 2

    def test_a_loser_whose_winner_left_no_record_is_reported(self, world: World) -> None:
        from app.application.ledger.exceptions import OperationAlreadyRecordedError

        original = _post(world)

        def winner_that_leaves_nothing() -> None:
            raise OperationAlreadyRecordedError("another transaction recorded this operation id first")

        world.store.before_commit = winner_that_leaves_nothing
        with pytest.raises(OperationAlreadyRecordedError, match="no record is visible"):
            _reverse(world, original)
