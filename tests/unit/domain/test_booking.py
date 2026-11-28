"""Booking the bank's business — the journal lines each operation is made of.

Transfer Service and Lending say what happened; which accounts the entry
moves is the ledger's rule. These tests pin that rule for each operation.
"""

from dataclasses import replace
from enum import Enum
from uuid import uuid4

import pytest

from app.domain.ledger import (
    BookingError,
    Direction,
    ExternalTransferPosting,
    InterestExceedsPaymentError,
    JournalEntry,
    LoanDisbursementPosting,
    LoanRepaymentPosting,
    NotACustomerAccountError,
    OperationId,
    PostingKind,
    SameAccountTransferError,
    TransferPosting,
    own_accounts,
)
from tests.support.ledger import ALICE, BOB, irr

CASH, LOANS, EXTERNAL_SETTLEMENT, FEE, INTEREST_INCOME = own_accounts()


class Foreign(str, Enum):
    """A currency ``Currency`` does not know yet."""

    USD = "USD"


def _booked(lines) -> list[tuple]:
    return [(line.account, line.direction, line.amount.amount) for line in lines]


def test_a_transfer_debits_its_source_for_the_amount_and_the_fee() -> None:
    transfer = TransferPosting(ALICE, BOB, irr(100), irr(25))

    assert transfer.kind is PostingKind.TRANSFER
    assert _booked(transfer.lines()) == [
        (ALICE, Direction.DEBIT, 125),
        (BOB, Direction.CREDIT, 100),
        (FEE, Direction.CREDIT, 25),
    ]


def test_a_transfer_without_a_fee_has_no_fee_leg() -> None:
    assert _booked(TransferPosting(ALICE, BOB, irr(100), irr(0)).lines()) == [
        (ALICE, Direction.DEBIT, 100),
        (BOB, Direction.CREDIT, 100),
    ]


def test_an_external_transfer_parks_its_amount_in_transit() -> None:
    """The money is owed to the rail from here on, until the rail settles it."""

    outward = ExternalTransferPosting(ALICE, irr(2_000), irr(25))

    assert outward.kind is PostingKind.EXTERNAL_TRANSFER
    assert _booked(outward.lines()) == [
        (ALICE, Direction.DEBIT, 2_025),
        (EXTERNAL_SETTLEMENT, Direction.CREDIT, 2_000),
        (FEE, Direction.CREDIT, 25),
    ]


def test_a_loan_disbursement_creates_the_customer_balance_out_of_a_loan() -> None:
    """Nothing leaves the bank's cash: an asset (the loan) and a liability (the
    customer's balance) appear together."""

    disbursed = LoanDisbursementPosting(BOB, irr(5_000))

    assert disbursed.kind is PostingKind.LOAN_DISBURSEMENT
    assert _booked(disbursed.lines()) == [
        (LOANS, Direction.DEBIT, 5_000),
        (BOB, Direction.CREDIT, 5_000),
    ]


def test_a_loan_repayment_pays_the_loan_down_and_keeps_the_interest() -> None:
    repaid = LoanRepaymentPosting(BOB, irr(1_100), irr(100))

    assert repaid.kind is PostingKind.LOAN_REPAYMENT
    assert _booked(repaid.lines()) == [
        (BOB, Direction.DEBIT, 1_100),
        (LOANS, Direction.CREDIT, 1_000),
        (INTEREST_INCOME, Direction.CREDIT, 100),
    ]


def test_a_repayment_without_interest_pays_the_loan_down_in_full() -> None:
    assert _booked(LoanRepaymentPosting(BOB, irr(1_100)).lines()) == [
        (BOB, Direction.DEBIT, 1_100),
        (LOANS, Direction.CREDIT, 1_100),
    ]


def test_a_repayment_that_is_all_interest_has_no_loan_leg() -> None:
    assert _booked(LoanRepaymentPosting(BOB, irr(100), irr(100)).lines()) == [
        (BOB, Direction.DEBIT, 100),
        (INTEREST_INCOME, Direction.CREDIT, 100),
    ]


def _one_of_each() -> list:
    return [
        TransferPosting(ALICE, BOB, irr(100), irr(25)),
        TransferPosting(ALICE, BOB, irr(100), irr(0)),
        ExternalTransferPosting(ALICE, irr(2_000), irr(25)),
        ExternalTransferPosting(ALICE, irr(2_000), irr(0)),
        LoanDisbursementPosting(BOB, irr(5_000)),
        LoanRepaymentPosting(BOB, irr(1_100), irr(100)),
        LoanRepaymentPosting(BOB, irr(1_100)),
        LoanRepaymentPosting(BOB, irr(100), irr(100)),
    ]


@pytest.mark.parametrize("posting", _one_of_each(), ids=lambda posting: repr(posting).split("(")[0])
def test_every_booking_is_a_balanced_entry_of_its_own_kind(posting) -> None:
    entry = JournalEntry.post(OperationId(f"{uuid4()}:execute"), posting.lines(), kind=posting.kind)

    assert entry.signed_total() == 0
    assert entry.kind is posting.kind
    assert entry.is_reversal is False and entry.is_adjustment is False


@pytest.mark.parametrize(
    "booking",
    [
        lambda: TransferPosting(CASH, BOB, irr(100), irr(0)),
        lambda: TransferPosting(ALICE, FEE, irr(100), irr(0)),
        lambda: TransferPosting(ALICE, LOANS, irr(100), irr(0)),
        lambda: ExternalTransferPosting(EXTERNAL_SETTLEMENT, irr(100), irr(0)),
        lambda: LoanDisbursementPosting(CASH, irr(100)),
        lambda: LoanRepaymentPosting(INTEREST_INCOME, irr(100)),
    ],
    ids=[
        "cash as the source",
        "fee income as the destination",
        "loans as the destination",
        "settlements as the source",
        "cash as the borrower",
        "interest income as the borrower",
    ],
)
def test_the_ledger_own_accounts_are_never_one_of_the_customers(booking) -> None:
    """They are touched only by the operations that own them."""
    with pytest.raises(NotACustomerAccountError, match="one of the ledger's own accounts"):
        booking()


def test_a_transfer_needs_two_accounts() -> None:
    with pytest.raises(SameAccountTransferError, match="needs two accounts"):
        TransferPosting(ALICE, ALICE, irr(100), irr(0))


def test_a_repayment_cannot_be_more_interest_than_it_pays() -> None:
    with pytest.raises(InterestExceedsPaymentError, match="cannot contain 101 of interest"):
        LoanRepaymentPosting(BOB, irr(100), irr(101))


@pytest.mark.parametrize(
    "booking",
    [
        lambda: TransferPosting(ALICE, BOB, irr(100), irr(25)),
        lambda: ExternalTransferPosting(ALICE, irr(2_000), irr(25)),
        lambda: LoanRepaymentPosting(BOB, irr(1_100), irr(100)),
    ],
    ids=["transfer", "external transfer", "loan repayment"],
)
def test_a_fee_or_an_interest_must_be_in_the_currency_of_its_amount(booking) -> None:
    """``Currency`` knows only rials today; the guard is written for the day it
    knows more."""
    posting = booking()
    part = "interest" if isinstance(posting, LoanRepaymentPosting) else "fee"
    foreign = replace(getattr(posting, part), currency=Foreign.USD)

    with pytest.raises(BookingError, match="currency of the amount"):
        replace(posting, **{part: foreign})


def test_the_kinds_are_the_four_operations_the_ledger_books() -> None:
    assert {kind.value for kind in PostingKind} == {
        "TRANSFER",
        "EXTERNAL_TRANSFER",
        "LOAN_DISBURSEMENT",
        "LOAN_REPAYMENT",
    }
