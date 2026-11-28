"""The bank's operations against real PostgreSQL: what each leaves in the journal,
and one posting per operation id under real parallelism.

The unit tests prove each operation's logic against in-memory fakes; these
prove the same behaviour survives the database — and pin what only the
database can show: the kind an entry books is stored and read back, its
corrections carry it, and ten threads sending one operation post it once.
"""

import pytest
from sqlalchemy import text

from app.application.ledger.balances import RebuildBalancesHandler
from app.application.ledger.commands.post_adjustment import (
    PostAdjustmentCommand,
    PostAdjustmentHandler,
)
from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.commands.post_operation import (
    PostOperationCommand,
    PostOperationHandler,
)
from app.application.ledger.commands.reverse_entry import ReverseEntryCommand, ReverseEntryHandler
from app.application.ledger.posting import PostingResult, PostingVerdict
from app.application.ledger.queries.get_operation import GetOperationHandler
from app.domain.ledger import (
    Direction,
    ExternalTransferPosting,
    JournalError,
    LoanDisbursementPosting,
    LoanRepaymentPosting,
    OperationId,
    PostingKind,
    TransferPosting,
    UnknownOperationError,
)
from tests.support.database import balance, count
from tests.support.ledger import (
    ALICE,
    BOB,
    FEE,
    INTEREST,
    LOANS,
    RAIL,
    irr,
    line,
    operation,
    transfer_lines,
)
from tests.support.parallel import in_parallel
from tests.support.world import open_world

THREADS = 10


def _post(uow_factory, operation_id: str, posting) -> PostingResult:
    return PostOperationHandler(uow_factory()).handle(
        PostOperationCommand(OperationId(operation_id), posting)
    )


def _kind_stored_for(engine, entry_id) -> str | None:
    """What the row itself says: read past the repository and the mapper."""
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT kind FROM journal_entries WHERE entry_id = :entry"), {"entry": entry_id}
        ).scalar_one()


def _entry(uow_factory, entry_id):
    with uow_factory() as uow:
        entry = uow.journal.get(entry_id)
        uow.rollback()
    assert entry is not None
    return entry


class TestWhatAnOperationLeavesBehind:
    @pytest.mark.parametrize(
        ("posting", "kind"),
        [
            (TransferPosting(ALICE, BOB, irr(100), irr(25)), PostingKind.TRANSFER),
            (ExternalTransferPosting(ALICE, irr(200), irr(25)), PostingKind.EXTERNAL_TRANSFER),
            (LoanDisbursementPosting(BOB, irr(5_000)), PostingKind.LOAN_DISBURSEMENT),
        ],
        ids=["a transfer", "an external transfer", "a loan disbursement"],
    )
    def test_the_entry_says_which_operation_it_books(self, uow_factory, engine, posting, kind):
        open_world(uow_factory)

        result = _post(uow_factory, "op-1:execute", posting)

        assert result.verdict is PostingVerdict.POSTED
        assert _kind_stored_for(engine, result.journal_entry_id) == kind.value
        entry = _entry(uow_factory, result.journal_entry_id)
        assert (entry.kind, entry.lines) == (kind, posting.lines())

    def test_a_loan_paid_out_and_paid_back(self, uow_factory, engine):
        open_world(uow_factory)

        disbursed = _post(uow_factory, "loan-7:disburse", LoanDisbursementPosting(BOB, irr(5_000)))
        repaid = _post(
            uow_factory, "loan-7:repayment-1", LoanRepaymentPosting(BOB, irr(1_100), irr(100))
        )

        assert (disbursed.verdict, repaid.verdict) == (PostingVerdict.POSTED, PostingVerdict.POSTED)
        assert (balance(engine, BOB), balance(engine, LOANS), balance(engine, INTEREST)) == (
            3_900,
            4_000,
            100,
        )
        assert (_kind_stored_for(engine, disbursed.journal_entry_id), _kind_stored_for(engine, repaid.journal_entry_id)) == (
            "LOAN_DISBURSEMENT",
            "LOAN_REPAYMENT",
        )
        with engine.connect() as connection:
            lines = connection.execute(
                text(
                    "SELECT line_no, account_reference, direction, amount FROM journal_lines"
                    " WHERE entry_id = :entry ORDER BY line_no"
                ),
                {"entry": repaid.journal_entry_id},
            ).all()
        assert lines == [
            (1, str(BOB), "DEBIT", 1_100),
            (2, str(LOANS), "CREDIT", 1_000),
            (3, str(INTEREST), "CREDIT", 100),
        ]

    def test_an_entry_posted_for_no_operation_in_particular_carries_no_kind(self, uow_factory, engine):
        """A funding entry, a capture: the ledger posts these, but they are nobody's operation."""
        world = open_world(uow_factory)

        result = PostJournalHandler(uow_factory()).handle(PostJournalCommand(operation(), transfer_lines()))

        assert _kind_stored_for(engine, result.journal_entry_id) is None
        assert _entry(uow_factory, result.journal_entry_id).kind is None
        with engine.connect() as connection:
            without_kind = connection.execute(
                text("SELECT count(*) FROM journal_entries WHERE kind IS NULL")
            ).scalar_one()
        assert without_kind == world.entries + 1


class TestWhatACorrectionLeavesBehind:
    def test_a_reversal_and_an_adjustment_book_the_operation_they_correct(self, uow_factory, engine):
        open_world(uow_factory)
        first = _post(uow_factory, "transfer-1:execute", TransferPosting(ALICE, BOB, irr(100), irr(25)))
        second = _post(uow_factory, "transfer-2:execute", TransferPosting(ALICE, BOB, irr(100), irr(25)))
        reversal = ReverseEntryHandler(uow_factory()).handle(
            ReverseEntryCommand(
                OperationId("transfer-1:reverse"), first.operation_id, "sent twice", "transfer-service"
            )
        )
        adjustment = PostAdjustmentHandler(uow_factory()).handle(
            PostAdjustmentCommand(
                OperationId("transfer-2:adjust"),
                second.operation_id,
                (line(ALICE, Direction.CREDIT, 25), line(FEE, Direction.DEBIT, 25)),
                reason="the fee was waived",
                requested_by="back-office",
            )
        )

        for correction in (reversal, adjustment):
            assert correction.verdict is PostingVerdict.POSTED
            assert _kind_stored_for(engine, correction.journal_entry_id) == "TRANSFER"
            assert _entry(uow_factory, correction.journal_entry_id).kind is PostingKind.TRANSFER
        # The first transfer is undone, the second lost only its fee.
        assert (balance(engine, ALICE), balance(engine, BOB), balance(engine, FEE)) == (900, 100, 0)


class TestOnePostingPerOperationId:
    def test_the_same_operation_sent_by_many_threads_posts_once(self, uow_factory, engine):
        world = open_world(uow_factory)
        command = PostOperationCommand(
            OperationId("transfer-42:execute"), TransferPosting(ALICE, BOB, irr(100), irr(25))
        )

        results = in_parallel(
            [lambda: PostOperationHandler(uow_factory()).handle(command) for _ in range(THREADS)]
        )

        verdicts = [result.verdict for result in results]
        assert verdicts.count(PostingVerdict.POSTED) == 1
        assert verdicts.count(PostingVerdict.DUPLICATE) == THREADS - 1
        assert len({result.journal_entry_id for result in results}) == 1  # one entry, pointed at by all
        assert (balance(engine, ALICE), balance(engine, BOB), balance(engine, FEE)) == (875, 100, 25)
        assert count(engine, "journal_entries") == world.entries + 1
        assert count(engine, "posting_operations") == world.entries + 1

    def test_a_refusal_is_recorded_once_however_many_threads_ask(self, uow_factory, engine):
        world = open_world(uow_factory)
        command = PostOperationCommand(
            OperationId("transfer-42:execute"), TransferPosting(ALICE, BOB, irr(10_000), irr(0))
        )

        results = in_parallel(
            [lambda: PostOperationHandler(uow_factory()).handle(command) for _ in range(THREADS)]
        )

        # The thread that committed first recorded the refusal; every other thread answers from it.
        assert [result.verdict for result in results] == [PostingVerdict.INSUFFICIENT_FUNDS] * THREADS
        assert [result.replayed for result in results].count(False) == 1
        assert len({result.detail for result in results}) == 1
        assert count(engine, "posting_operations") == world.entries + 1
        assert count(engine, "journal_entries") == world.entries


class TestOperationsThatShareTheLedgerOwnAccounts:
    """Every fee lands on one account and every loan on two: the bank's own
    accounts are where the whole platform's operations meet."""

    def test_many_transfers_paying_a_fee_queue_on_the_fee_income(self, uow_factory, engine):
        open_world(uow_factory)

        def paying(number: int):
            def job() -> PostingVerdict:
                return _post(
                    uow_factory,
                    f"transfer-{number}:execute",
                    TransferPosting(ALICE, BOB, irr(90), irr(10)),
                ).verdict

            return job

        verdicts = in_parallel([paying(number) for number in range(THREADS)])

        assert verdicts == [PostingVerdict.POSTED] * THREADS  # ten times 100 is exactly Alice's 1,000
        assert (balance(engine, ALICE), balance(engine, BOB), balance(engine, FEE)) == (0, 900, 100)
        assert RebuildBalancesHandler(uow_factory()).discrepancies() == ()

    def test_loans_paid_out_and_paid_back_at_once_leave_the_books_agreeing(self, uow_factory, engine):
        open_world(uow_factory)

        def disburse(number: int):
            def job() -> PostingResult:
                return _post(
                    uow_factory, f"loan-out-{number}", LoanDisbursementPosting(BOB, irr(5_000))
                )

            return job

        def repay(number: int):
            def job() -> PostingResult:
                return _post(
                    uow_factory,
                    f"loan-in-{number}",
                    LoanRepaymentPosting(BOB, irr(1_100), irr(100)),
                )

            return job

        results = in_parallel(
            [disburse(number) for number in range(3)] + [repay(number) for number in range(3)]
        )

        assert all(isinstance(result, PostingResult) for result in results)  # nobody failed
        paid_out = sum(
            result.verdict is PostingVerdict.POSTED and result.operation_id.value.startswith("loan-out")
            for result in results
        )
        paid_back = sum(result.verdict is PostingVerdict.POSTED for result in results) - paid_out
        # Whichever order they landed in, each posted operation moved exactly what it says.
        assert (balance(engine, BOB), balance(engine, LOANS), balance(engine, INTEREST)) == (
            5_000 * paid_out - 1_100 * paid_back,
            5_000 * paid_out - 1_000 * paid_back,
            100 * paid_back,
        )
        assert RebuildBalancesHandler(uow_factory()).discrepancies() == ()


class TestAskingForAnOperation:
    def test_the_outcome_is_read_back_exactly_as_it_was_recorded(self, uow_factory):
        open_world(uow_factory)
        posted = _post(uow_factory, "transfer-1:execute", TransferPosting(ALICE, BOB, irr(100), irr(25)))
        refused = _post(uow_factory, "transfer-2:execute", TransferPosting(ALICE, BOB, irr(10_000), irr(0)))

        found = GetOperationHandler(uow_factory()).handle(OperationId("transfer-1:execute"))
        found_refused = GetOperationHandler(uow_factory()).handle(OperationId("transfer-2:execute"))

        assert found == PostingResult(
            PostingVerdict.DUPLICATE,
            OperationId("transfer-1:execute"),
            posted.journal_entry_id,
            None,
            True,
        )
        assert found_refused == PostingResult(
            PostingVerdict.INSUFFICIENT_FUNDS,
            OperationId("transfer-2:execute"),
            None,
            refused.detail,
            True,
        )

    def test_an_operation_nobody_recorded_is_unknown(self, uow_factory):
        open_world(uow_factory)

        with pytest.raises(UnknownOperationError, match="is unknown: nothing was posted under it"):
            GetOperationHandler(uow_factory()).handle(OperationId("transfer-99:execute"))

    def test_an_operation_the_ledger_could_not_book_leaves_its_id_as_new_as_ever(self, uow_factory):
        open_world(uow_factory)

        with pytest.raises(JournalError):
            _post(uow_factory, "transfer-42:execute", TransferPosting(ALICE, ALICE, irr(100), irr(0)))
        with pytest.raises(UnknownOperationError):
            GetOperationHandler(uow_factory()).handle(OperationId("transfer-42:execute"))

        corrected = _post(uow_factory, "transfer-42:execute", TransferPosting(ALICE, BOB, irr(100), irr(0)))
        assert corrected.verdict is PostingVerdict.POSTED


class TestWhatIsRefusedBeforeAnythingIsRecorded:
    @pytest.mark.parametrize(
        "booking",
        [
            lambda: TransferPosting(ALICE, ALICE, irr(100), irr(0)),
            lambda: TransferPosting(ALICE, RAIL, irr(100), irr(0)),
            lambda: ExternalTransferPosting(FEE, irr(100), irr(0)),
            lambda: LoanDisbursementPosting(LOANS, irr(100)),
            lambda: LoanRepaymentPosting(BOB, irr(100), irr(101)),
        ],
        ids=[
            "a transfer from an account to itself",
            "an own account as the destination",
            "an own account as the source",
            "an own account as the borrower",
            "more interest than the repayment pays",
        ],
    )
    def test_it_leaves_no_trace_in_the_journal_or_the_operations(self, uow_factory, engine, booking):
        world = open_world(uow_factory)

        with pytest.raises(JournalError):
            _post(uow_factory, "impossible:execute", booking())

        assert count(engine, "journal_entries") == world.entries
        assert count(engine, "journal_lines") == world.lines
        assert count(engine, "posting_operations") == world.entries
        assert balance(engine, ALICE) == 1_000
