"""PostOperationHandler — the bank's operations as Transfer and Lending ask for them (in-memory ports).

The PostgreSQL-backed guarantees are covered by the integration suite;
these tests pin the use case's own logic: what each operation does to the
accounts, what is recorded under the operation id, and how the ledger
answers a repeated, a changed or an impossible request.

Alice starts with 1,000,000 and Bob with nothing. The ledger's own
accounts exist and are empty.
"""

from uuid import uuid4

import pytest

from app.application.ledger.commands.post_operation import (
    PostOperationCommand,
    PostOperationHandler,
)
from app.application.ledger.posting import PostingResult, PostingVerdict
from app.domain.ledger import (
    ExternalTransferPosting,
    InterestExceedsPaymentError,
    JournalEntry,
    LedgerAccountStatus,
    LoanDisbursementPosting,
    LoanRepaymentPosting,
    NotACustomerAccountError,
    OperationId,
    OperationRequestMismatchError,
    PostingKind,
    PostingOperation,
    RequestFingerprint,
    SameAccountTransferError,
    TransferPosting,
    apply_entry,
)
from tests.support.ledger import (
    ALICE,
    BOB,
    CASH,
    FEE,
    INTEREST,
    LOANS,
    RAIL,
    irr,
    operation,
    status_changed,
)
from tests.unit.application.fakes import InMemoryUnitOfWork, World


def _post(world: World, posting, operation_id: OperationId | None = None) -> PostingResult:
    return PostOperationHandler(InMemoryUnitOfWork(world.store)).handle(
        PostOperationCommand(operation_id or operation(), posting)
    )


def _balance(world: World, reference) -> int:
    return world.store.accounts[reference].balance.amount


class TestATransfer:
    def test_it_moves_the_amount_and_keeps_the_fee(self, world: World) -> None:
        result = _post(world, TransferPosting(ALICE, BOB, irr(1_000), irr(25)))

        assert (result.verdict, result.replayed) == (PostingVerdict.POSTED, False)
        assert (_balance(world, ALICE), _balance(world, BOB), _balance(world, FEE)) == (
            998_975,
            1_000,
            25,
        )
        entry = world.store.entries[result.journal_entry_id]
        assert entry.kind is PostingKind.TRANSFER
        assert [(line.account, line.direction.value, line.amount.amount) for line in entry.lines] == [
            (ALICE, "DEBIT", 1_025),
            (BOB, "CREDIT", 1_000),
            (FEE, "CREDIT", 25),
        ]

    def test_the_fee_is_part_of_what_the_source_must_have_available(self, world: World) -> None:
        """Alice holds exactly the amount: the fee on top of it is more than she has."""

        result = _post(world, TransferPosting(ALICE, BOB, irr(1_000_000), irr(25)))

        assert result.verdict is PostingVerdict.INSUFFICIENT_FUNDS
        assert (_balance(world, ALICE), _balance(world, BOB), _balance(world, FEE)) == (
            1_000_000,
            0,
            0,
        )

    def test_a_frozen_destination_still_receives_money(self, world: World) -> None:
        world.store.accounts[BOB] = status_changed(world.store.accounts[BOB], LedgerAccountStatus.FROZEN)

        result = _post(world, TransferPosting(ALICE, BOB, irr(1_000), irr(0)))

        assert result.verdict is PostingVerdict.POSTED
        assert _balance(world, BOB) == 1_000

    def test_a_frozen_source_pays_nothing(self, world: World) -> None:
        world.store.accounts[ALICE] = status_changed(
            world.store.accounts[ALICE], LedgerAccountStatus.FROZEN
        )

        result = _post(world, TransferPosting(ALICE, BOB, irr(1_000), irr(0)))

        assert result.verdict is PostingVerdict.ACCOUNT_INELIGIBLE
        assert (_balance(world, ALICE), _balance(world, BOB)) == (1_000_000, 0)


class TestAnExternalTransfer:
    def test_it_parks_the_amount_in_transit_until_the_rail_settles(self, world: World) -> None:
        result = _post(world, ExternalTransferPosting(ALICE, irr(2_000), irr(25)))

        assert result.verdict is PostingVerdict.POSTED
        assert (_balance(world, ALICE), _balance(world, RAIL), _balance(world, FEE)) == (
            997_975,
            2_000,
            25,
        )
        assert world.store.entries[result.journal_entry_id].kind is PostingKind.EXTERNAL_TRANSFER


class TestLending:
    def test_a_disbursement_creates_the_customer_balance_out_of_a_loan(self, world: World) -> None:
        result = _post(world, LoanDisbursementPosting(BOB, irr(5_000)))

        assert result.verdict is PostingVerdict.POSTED
        # Nothing left the bank's cash: a loan asset and a deposit appeared together.
        assert (_balance(world, BOB), _balance(world, LOANS), _balance(world, CASH)) == (
            5_000,
            5_000,
            1_000_000,
        )
        assert world.store.entries[result.journal_entry_id].kind is PostingKind.LOAN_DISBURSEMENT

    def test_a_repayment_pays_the_loan_down_and_keeps_the_interest(self, world: World) -> None:
        _post(world, LoanDisbursementPosting(BOB, irr(5_000)))

        result = _post(world, LoanRepaymentPosting(BOB, irr(1_100), irr(100)))

        assert result.verdict is PostingVerdict.POSTED
        assert (_balance(world, BOB), _balance(world, LOANS), _balance(world, INTEREST)) == (
            3_900,
            4_000,
            100,
        )
        assert world.store.entries[result.journal_entry_id].kind is PostingKind.LOAN_REPAYMENT

    def test_a_repayment_cannot_pay_down_more_than_the_bank_is_owed(self, world: World) -> None:
        """The loans account never goes below zero, whoever can afford the payment:
        an overpayment is refused whole."""
        _post(world, LoanDisbursementPosting(BOB, irr(1_000)))  # all the bank is owed

        result = _post(world, LoanRepaymentPosting(ALICE, irr(2_000)))  # Alice can afford it

        assert result.verdict is PostingVerdict.INSUFFICIENT_FUNDS
        assert "'LOANS'" in result.detail  # the loan account is what is short, not Alice
        assert (_balance(world, ALICE), _balance(world, LOANS)) == (1_000_000, 1_000)  # nothing moved

    def test_a_repayment_the_borrower_cannot_afford_is_refused(self, world: World) -> None:
        result = _post(world, LoanRepaymentPosting(BOB, irr(1_100), irr(100)))

        assert result.verdict is PostingVerdict.INSUFFICIENT_FUNDS
        assert (_balance(world, BOB), _balance(world, LOANS), _balance(world, INTEREST)) == (0, 0, 0)


class TestWhatIsRecorded:
    def test_the_outcome_is_recorded_under_the_operation_id(self, world: World) -> None:
        posted_id, refused_id = OperationId("transfer-1:execute"), OperationId("transfer-2:execute")
        posted = _post(world, TransferPosting(ALICE, BOB, irr(1_000), irr(0)), posted_id)
        refused = _post(world, TransferPosting(ALICE, BOB, irr(10_000_000), irr(0)), refused_id)

        assert world.store.operations[posted_id].journal_entry_id == posted.journal_entry_id
        assert world.store.operations[refused_id].is_posted is False
        assert refused.journal_entry_id is None

    def test_a_request_repeated_posts_once_and_replays_its_outcome(self, world: World) -> None:
        operation_id = OperationId("transfer-42:execute")
        transfer = TransferPosting(ALICE, BOB, irr(1_000), irr(25))
        first = _post(world, transfer, operation_id)

        second = _post(world, transfer, operation_id)

        assert (second.verdict, second.replayed) == (PostingVerdict.DUPLICATE, True)
        assert second.journal_entry_id == first.journal_entry_id
        assert (_balance(world, ALICE), _balance(world, BOB), _balance(world, FEE)) == (
            998_975,
            1_000,
            25,
        )
        assert world.posted() == 1

    def test_a_refused_operation_stays_refused_under_its_id(self, world: World) -> None:
        operation_id = OperationId("transfer-42:execute")
        transfer = TransferPosting(ALICE, BOB, irr(10_000_000), irr(0))
        _post(world, transfer, operation_id)
        _post(world, LoanDisbursementPosting(ALICE, irr(20_000_000)))  # she can afford it now

        again = _post(world, transfer, operation_id)
        later = _post(world, transfer)  # a new operation id is a new attempt

        assert (again.verdict, again.replayed) == (PostingVerdict.INSUFFICIENT_FUNDS, True)
        assert later.verdict is PostingVerdict.POSTED


class TestWhatIsRefusedBeforeAnythingIsRecorded:
    @pytest.mark.parametrize(
        "booking",
        [
            lambda: TransferPosting(ALICE, ALICE, irr(100), irr(0)),
            lambda: TransferPosting(ALICE, FEE, irr(100), irr(0)),
            lambda: TransferPosting(CASH, BOB, irr(100), irr(0)),
            lambda: ExternalTransferPosting(RAIL, irr(100), irr(0)),
            lambda: LoanDisbursementPosting(CASH, irr(100)),
            lambda: LoanRepaymentPosting(INTEREST, irr(100)),
            lambda: LoanRepaymentPosting(BOB, irr(100), irr(101)),
        ],
        ids=[
            "a transfer from an account to itself",
            "fee income as the destination",
            "cash as the source",
            "settlements in transit as the source",
            "cash as the borrower",
            "interest income as the borrower",
            "more interest than the repayment pays",
        ],
    )
    def test_an_operation_that_cannot_be_booked_leaves_no_trace(
        self, world: World, booking
    ) -> None:
        operation_id = OperationId("impossible:execute")

        with pytest.raises(
            (SameAccountTransferError, NotACustomerAccountError, InterestExceedsPaymentError)
        ):
            PostOperationHandler(InMemoryUnitOfWork(world.store)).handle(
                PostOperationCommand(operation_id, booking())
            )

        assert operation_id not in world.store.operations
        assert world.posted() == 0
        assert _balance(world, ALICE) == 1_000_000


class TestTheOperationId:
    def test_the_same_operation_id_for_another_request_is_a_conflict(self, world: World) -> None:
        operation_id = OperationId("transfer-42:execute")
        _post(world, TransferPosting(ALICE, BOB, irr(1_000), irr(0)), operation_id)

        with pytest.raises(OperationRequestMismatchError, match="different request"):
            _post(world, TransferPosting(ALICE, BOB, irr(2_000), irr(0)), operation_id)

        assert _balance(world, BOB) == 1_000  # nothing of the other request moved
        assert world.posted() == 1

    def test_the_loser_of_a_race_replays_the_winner_outcome(self, world: World) -> None:
        """Two requests with one operation id passed the first look-up; the
        winner committed first and the loser's insert was refused."""
        operation_id = OperationId("transfer-42:execute")
        transfer = TransferPosting(ALICE, BOB, irr(1_000), irr(25))
        lines = transfer.lines()
        winner = JournalEntry.post(operation_id, lines, kind=transfer.kind, entry_id=uuid4())

        def concurrent_winner() -> None:
            for account in apply_entry(winner, world.store.accounts.values()).accounts:
                world.store.accounts[account.reference] = account
            world.store.entries[winner.entry_id] = winner
            world.store.operations[operation_id] = PostingOperation.posted(
                operation_id, RequestFingerprint.of(lines), winner.entry_id
            )

        world.store.before_commit = concurrent_winner
        result = _post(world, transfer, operation_id)

        assert (result.verdict, result.replayed) == (PostingVerdict.DUPLICATE, True)
        assert result.journal_entry_id == winner.entry_id
        assert _balance(world, BOB) == 1_000  # posted exactly once
        assert world.posted() == 1
