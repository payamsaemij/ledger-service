"""Reversals and adjustments against real PostgreSQL.

The unit tests prove the correction use cases' logic against in-memory
fakes; these prove the same behaviour survives the database: a correction
is written with its reference and its justification, rows read back
rebuild the domain entry, a repeated request is answered from the record,
the statement shows a reversal next to the entry it undoes, and
corrections racing each other are decided by the row locks.

Every test starts from a world where Alice holds 1,000; the entry the
tests correct is Alice paying Bob 100 and a fee of 25.
"""

import uuid

from sqlalchemy import text

from app.application.ledger.commands.post_adjustment import (
    PostAdjustmentCommand,
    PostAdjustmentHandler,
)
from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.commands.reverse_entry import ReverseEntryCommand, ReverseEntryHandler
from app.application.ledger.maintenance.rebuild_balances import RebuildBalancesHandler
from app.application.ledger.posting import PostingResult, PostingVerdict
from app.application.ledger.queries.get_statement import GetStatementHandler
from app.domain.ledger import (
    Direction,
    EntryAlreadyReversedError,
    EntryHasAdjustmentsError,
    OperationId,
)
from tests.support.database import balance, count
from tests.support.ledger import ALICE, BOB, FEE, line, operation, transfer_lines
from tests.support.parallel import in_parallel
from tests.support.world import open_world

THREADS = 10
JUSTIFICATION = {"reason": "sent twice", "requested_by": "transfer-service"}


def _post(uow_factory, lines=None) -> PostingResult:
    return PostJournalHandler(uow_factory()).handle(
        PostJournalCommand(operation(), lines or transfer_lines())
    )


def _reverse(uow_factory, target: OperationId, operation_id: OperationId | None = None) -> PostingResult:
    command = ReverseEntryCommand(operation_id or operation(), target, **JUSTIFICATION)
    return ReverseEntryHandler(uow_factory()).handle(command)


def _waive_the_fee(uow_factory, target: OperationId) -> PostingResult:
    """Correct the transfer's fee: give Alice the 25 back out of fee income."""
    command = PostAdjustmentCommand(
        operation(),
        target,
        (line(ALICE, Direction.CREDIT, 25), line(FEE, Direction.DEBIT, 25)),
        reason="the fee was waived",
        requested_by="back-office",
    )
    return PostAdjustmentHandler(uow_factory()).handle(command)


def _lines_of(engine, entry_id) -> list[tuple]:
    with engine.connect() as connection:
        return (
            connection.execute(
                text(
                    "SELECT line_no, account_reference, direction, amount FROM journal_lines"
                    " WHERE entry_id = :entry ORDER BY line_no"
                ),
                {"entry": entry_id},
            )
            .all()
        )


def _correction_of(engine, entry_id) -> tuple:
    """(reverses_entry_id, adjusts_entry_id, reason, requested_by) of one entry row."""
    with engine.connect() as connection:
        return tuple(
            connection.execute(
                text(
                    "SELECT reverses_entry_id, adjusts_entry_id, reason, requested_by"
                    " FROM journal_entries WHERE entry_id = :entry"
                ),
                {"entry": entry_id},
            ).one()
        )


class TestWhatAReversalWrites:
    def test_the_reversal_its_reference_and_its_outcome_are_written_together(
        self, uow_factory, engine
    ):
        world = open_world(uow_factory)
        original = _post(uow_factory)
        reversal_id = OperationId("transfer-42:reverse")

        result = _reverse(uow_factory, original.operation_id, reversal_id)

        assert result.verdict is PostingVerdict.POSTED
        assert (balance(engine, ALICE), balance(engine, BOB), balance(engine, FEE)) == (1_000, 0, 0)
        assert count(engine, "journal_entries") == world.entries + 2  # the posting and its reversal
        assert count(engine, "journal_lines") == world.lines + 6
        assert _correction_of(engine, result.journal_entry_id) == (
            original.journal_entry_id,
            None,
            "sent twice",
            "transfer-service",
        )
        assert _correction_of(engine, original.journal_entry_id) == (None, None, None, None)  # untouched
        with engine.connect() as connection:
            recorded = connection.execute(
                text("SELECT journal_entry_id FROM posting_operations WHERE operation_id = :operation"),
                {"operation": str(reversal_id)},
            ).scalar_one()
        assert recorded == result.journal_entry_id

    def test_the_reversal_lines_mirror_the_original_line_by_line(self, uow_factory, engine):
        open_world(uow_factory)
        original = _post(uow_factory)

        reversal = _reverse(uow_factory, original.operation_id)

        original_lines = _lines_of(engine, original.journal_entry_id)
        assert [tuple(row) for row in _lines_of(engine, reversal.journal_entry_id)] == [
            (number, account, "CREDIT" if direction == "DEBIT" else "DEBIT", amount)
            for number, account, direction, amount in original_lines
        ]

    def test_rows_read_back_rebuild_the_correction(self, uow_factory):
        open_world(uow_factory)
        original = _post(uow_factory)
        reversal = _reverse(uow_factory, original.operation_id)

        with uow_factory() as uow:
            entry = uow.journal.get(reversal.journal_entry_id)
            found = uow.journal.find_by_operation(reversal.operation_id)
            uow.rollback()

        assert entry is not None and found == entry
        assert entry.reverses_entry_id == original.journal_entry_id
        assert (entry.reason, entry.requested_by) == ("sent twice", "transfer-service")
        assert (entry.is_reversal, entry.is_adjustment) == (True, False)

    def test_a_replay_is_answered_from_the_record(self, uow_factory, engine):
        world = open_world(uow_factory)
        original = _post(uow_factory)
        command = ReverseEntryCommand(operation(), original.operation_id, **JUSTIFICATION)
        first = ReverseEntryHandler(uow_factory()).handle(command)

        second = ReverseEntryHandler(uow_factory()).handle(command)

        assert (second.verdict, second.replayed) == (PostingVerdict.DUPLICATE, True)
        assert second.journal_entry_id == first.journal_entry_id
        assert count(engine, "journal_entries") == world.entries + 2

    def test_a_refused_reversal_persists_only_its_outcome(self, uow_factory, engine):
        world = open_world(uow_factory)
        original = _post(uow_factory)
        _post(uow_factory, (line(BOB, Direction.DEBIT, 90), line(FEE, Direction.CREDIT, 90)))

        result = _reverse(uow_factory, original.operation_id)

        assert result.verdict is PostingVerdict.INSUFFICIENT_FUNDS
        assert count(engine, "journal_entries") == world.entries + 2  # the posting and Bob's spending
        with engine.connect() as connection:
            recorded = connection.execute(
                text("SELECT rejection_reason FROM posting_operations WHERE operation_id = :operation"),
                {"operation": str(result.operation_id)},
            ).scalar_one()
        assert recorded == "INSUFFICIENT_FUNDS"
        with uow_factory() as uow:
            assert uow.journal.reversal_of(original.journal_entry_id) is None  # still reversible
            uow.rollback()

    def test_the_balances_still_agree_with_the_journal(self, uow_factory):
        open_world(uow_factory)
        original = _post(uow_factory)
        _reverse(uow_factory, original.operation_id)

        assert RebuildBalancesHandler(uow_factory()).discrepancies() == ()


class TestTheReversalLookUps:
    def test_the_reversal_of_an_entry_is_found_and_nothing_else_is(self, uow_factory):
        open_world(uow_factory)
        original = _post(uow_factory)
        reversal = _reverse(uow_factory, original.operation_id)

        with uow_factory() as uow:
            found = uow.journal.reversal_of(original.journal_entry_id)
            assert uow.journal.reversal_of(reversal.journal_entry_id) is None
            assert uow.journal.reversal_of(uuid.uuid4()) is None
            uow.rollback()

        assert found is not None and found.entry_id == reversal.journal_entry_id

    def test_an_adjustment_counts_until_it_is_reversed(self, uow_factory):
        open_world(uow_factory)
        original = _post(uow_factory)
        waiver = _waive_the_fee(uow_factory, original.operation_id)

        with uow_factory() as uow:
            open_adjustments = uow.journal.open_adjustments_of(original.journal_entry_id)
            uow.rollback()
        assert [entry.entry_id for entry in open_adjustments] == [waiver.journal_entry_id]

        _reverse(uow_factory, waiver.operation_id)

        with uow_factory() as uow:
            assert uow.journal.open_adjustments_of(original.journal_entry_id) == ()
            uow.rollback()


class TestTheStatement:
    def test_the_reversal_shows_next_to_the_entry_it_undoes(self, uow_factory):
        open_world(uow_factory)
        original = _post(uow_factory)
        reversal = _reverse(uow_factory, original.operation_id)

        page = GetStatementHandler(uow_factory()).handle(ALICE, limit=10)

        newest, oldest = page.rows[0].line, page.rows[1].line
        assert newest.entry_id == reversal.journal_entry_id
        assert newest.reverses_entry_id == original.journal_entry_id
        assert (newest.direction, newest.amount.amount) == (Direction.CREDIT, 125)
        assert oldest.entry_id == original.journal_entry_id
        assert (oldest.direction, oldest.amount.amount, oldest.reverses_entry_id) == (
            Direction.DEBIT,
            125,
            None,
        )
        assert (page.opening_balance, page.closing_balance) == (0, 1_000)  # back where Alice started


class TestWhatAnAdjustmentWrites:
    def test_the_adjustment_its_reference_and_its_outcome_are_written_together(
        self, uow_factory, engine
    ):
        world = open_world(uow_factory)
        original = _post(uow_factory)

        adjustment = _waive_the_fee(uow_factory, original.operation_id)

        assert adjustment.verdict is PostingVerdict.POSTED
        assert (balance(engine, ALICE), balance(engine, FEE)) == (900, 0)
        assert count(engine, "journal_entries") == world.entries + 2
        assert _correction_of(engine, adjustment.journal_entry_id) == (
            None,
            original.journal_entry_id,
            "the fee was waived",
            "back-office",
        )
        with uow_factory() as uow:
            entry = uow.journal.get(adjustment.journal_entry_id)
            uow.rollback()
        assert entry is not None and entry.is_adjustment


class TestCorrectionsRacing:
    def test_the_same_reversal_sent_by_many_threads_posts_once(self, uow_factory, engine):
        world = open_world(uow_factory)
        original = _post(uow_factory)
        command = ReverseEntryCommand(operation(), original.operation_id, **JUSTIFICATION)

        results = in_parallel(
            [lambda: ReverseEntryHandler(uow_factory()).handle(command) for _ in range(THREADS)]
        )

        verdicts = [result.verdict for result in results]
        assert verdicts.count(PostingVerdict.POSTED) == 1
        assert verdicts.count(PostingVerdict.DUPLICATE) == THREADS - 1
        assert balance(engine, ALICE) == 1_000  # reversed once, not ten times
        assert count(engine, "journal_entries") == world.entries + 2

    def test_an_entry_reversed_by_many_threads_is_reversed_once(self, uow_factory, engine):
        world = open_world(uow_factory)
        original = _post(uow_factory)

        results = in_parallel(
            [
                (lambda: _reversal_of(uow_factory, original.operation_id))
                for _ in range(THREADS)
            ]
        )

        posted = [result for result in results if isinstance(result, PostingResult)]
        refused = [result for result in results if isinstance(result, EntryAlreadyReversedError)]
        assert [r for r in results if r not in posted and r not in refused] == []  # nothing else
        assert len(posted) == 1 and posted[0].verdict is PostingVerdict.POSTED
        assert len(refused) == THREADS - 1
        assert {error.reversal_entry_id for error in refused} == {posted[0].journal_entry_id}
        assert (balance(engine, ALICE), balance(engine, BOB), balance(engine, FEE)) == (1_000, 0, 0)
        assert count(engine, "journal_entries") == world.entries + 2

    def test_an_adjustment_and_a_reversal_racing_for_one_entry_never_both_land(
        self, uow_factory, engine
    ):
        """Whichever takes the locks first lands, and only it: an adjustment
        refuses an entry that is already reversed, and a reversal refuses an
        entry that still has an adjustment."""
        open_world(uow_factory)
        original = _post(uow_factory)

        reversal, adjustment = in_parallel(
            [
                lambda: _reversal_of(uow_factory, original.operation_id),
                lambda: _waiver_of(uow_factory, original.operation_id),
            ]
        )

        outcomes = (reversal, adjustment)
        known = (PostingResult, EntryAlreadyReversedError, EntryHasAdjustmentsError)
        assert [outcome for outcome in outcomes if not isinstance(outcome, known)] == []  # nothing else
        landed = [outcome for outcome in outcomes if isinstance(outcome, PostingResult)]
        assert len(landed) == 1 and landed[0].verdict is PostingVerdict.POSTED
        if isinstance(reversal, PostingResult):
            assert isinstance(adjustment, EntryAlreadyReversedError)
            assert (balance(engine, ALICE), balance(engine, BOB), balance(engine, FEE)) == (1_000, 0, 0)
        else:
            assert isinstance(reversal, EntryHasAdjustmentsError)
            assert (balance(engine, ALICE), balance(engine, BOB), balance(engine, FEE)) == (900, 100, 0)
        assert RebuildBalancesHandler(uow_factory()).discrepancies() == ()


def _reversal_of(uow_factory, target: OperationId):
    command = ReverseEntryCommand(operation(), target, **JUSTIFICATION)
    return ReverseEntryHandler(uow_factory()).handle(command)


def _waiver_of(uow_factory, target: OperationId):
    command = PostAdjustmentCommand(
        operation(),
        target,
        (line(ALICE, Direction.CREDIT, 25), line(FEE, Direction.DEBIT, 25)),
        reason="the fee was waived",
        requested_by="back-office",
    )
    return PostAdjustmentHandler(uow_factory()).handle(command)
