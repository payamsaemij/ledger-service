"""apply_entry, RequestFingerprint and PostingOperation — the posting core."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.domain.ledger import (
    AccountNotProvisionedError,
    AccountReference,
    Currency,
    Direction,
    FloorBreachError,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    Money,
    OperationId,
    OperationRequestMismatchError,
    PostingOperation,
    PostingOperationError,
    RejectionReason,
    RequestFingerprint,
    apply_entry,
    default_chart,
)

ALICE = AccountReference("901019700101123456")
BOB = AccountReference("902019850522678907")
CAROL = AccountReference("903019850522678901")
FEE = AccountReference.fee_income()


def _irr(amount: int) -> Money:
    return Money(amount, Currency.IRR)


def _line(account: AccountReference, direction: Direction, amount: int) -> JournalLine:
    return JournalLine(account, direction, _irr(amount))


def _account(reference: AccountReference, balance: int) -> LedgerAccount:
    """Provisioned at zero, then funded by a journal line on its normal side."""
    account = LedgerAccount.provision(reference, default_chart())
    if balance == 0:
        return account
    return account.apply_lines((_line(reference, account.normal_balance, balance),))


def _entry(*lines: JournalLine) -> JournalEntry:
    return JournalEntry.post(OperationId(f"{uuid4()}:execute"), lines)


# --- apply_entry -------------------------------------------------------------


def test_apply_entry_returns_the_touched_accounts_in_new_states() -> None:
    alice, bob, fee = _account(ALICE, 1_000), _account(BOB, 0), _account(FEE, 0)
    entry = _entry(
        _line(ALICE, Direction.DEBIT, 110),
        _line(BOB, Direction.CREDIT, 100),
        _line(FEE, Direction.CREDIT, 10),
    )

    applied = apply_entry(entry, (alice, bob, fee))

    assert {account.reference: account.balance.amount for account in applied.accounts} == {
        ALICE: 890,
        BOB: 100,
        FEE: 10,
    }
    assert applied.entry is entry
    assert alice.balance == _irr(1_000)  # the inputs are untouched


def test_one_refused_account_refuses_the_whole_entry() -> None:
    entry = _entry(_line(ALICE, Direction.DEBIT, 500), _line(BOB, Direction.CREDIT, 500))

    with pytest.raises(FloorBreachError):
        apply_entry(entry, (_account(ALICE, 100), _account(BOB, 0)))


def test_a_line_on_an_unknown_account_refuses_the_entry() -> None:
    entry = _entry(_line(ALICE, Direction.DEBIT, 10), _line(CAROL, Direction.CREDIT, 10))

    with pytest.raises(AccountNotProvisionedError, match="not provisioned"):
        apply_entry(entry, (_account(ALICE, 1_000),))


# --- RequestFingerprint ------------------------------------------------------


def test_fingerprint_ignores_line_order() -> None:
    lines = (_line(ALICE, Direction.DEBIT, 10), _line(BOB, Direction.CREDIT, 10))

    assert RequestFingerprint.of(lines) == RequestFingerprint.of(tuple(reversed(lines)))


def test_fingerprint_follows_every_financial_field() -> None:
    base = RequestFingerprint.of(
        (_line(ALICE, Direction.DEBIT, 10), _line(BOB, Direction.CREDIT, 10))
    )

    other_amount = RequestFingerprint.of(
        (_line(ALICE, Direction.DEBIT, 11), _line(BOB, Direction.CREDIT, 11))
    )
    other_direction = RequestFingerprint.of(
        (_line(ALICE, Direction.CREDIT, 10), _line(BOB, Direction.DEBIT, 10))
    )
    other_account = RequestFingerprint.of(
        (_line(ALICE, Direction.DEBIT, 10), _line(CAROL, Direction.CREDIT, 10))
    )

    assert base not in {other_amount, other_direction, other_account}


# --- PostingOperation --------------------------------------------------------


def _fingerprint() -> RequestFingerprint:
    return RequestFingerprint.of(
        (_line(ALICE, Direction.DEBIT, 10), _line(BOB, Direction.CREDIT, 10))
    )


def test_an_operation_is_exactly_one_of_posted_or_rejected() -> None:
    operation_id = OperationId("op-1")
    with pytest.raises(PostingOperationError, match="exactly one"):
        PostingOperation(
            operation_id=operation_id,
            request_fingerprint=_fingerprint(),
            recorded_at=datetime.now(UTC),
        )
    with pytest.raises(PostingOperationError, match="exactly one"):
        PostingOperation(
            operation_id=operation_id,
            request_fingerprint=_fingerprint(),
            recorded_at=datetime.now(UTC),
            journal_entry_id=uuid4(),
            rejection_reason=RejectionReason.ACCOUNT_INELIGIBLE,
            rejection_detail="both at once",
        )


def test_an_operation_replays_only_its_own_request() -> None:
    operation = PostingOperation.posted(OperationId("op-1"), _fingerprint(), uuid4())
    assert operation.is_posted

    operation.require_same_request(_fingerprint())  # the same request: fine

    other = RequestFingerprint.of(
        (_line(ALICE, Direction.DEBIT, 11), _line(BOB, Direction.CREDIT, 11))
    )
    with pytest.raises(OperationRequestMismatchError, match="different request"):
        operation.require_same_request(other)


def test_a_rejected_operation_carries_its_reason() -> None:
    operation = PostingOperation.rejected(
        OperationId("op-2"), _fingerprint(), RejectionReason.INSUFFICIENT_FUNDS, "why"
    )

    assert not operation.is_posted
    assert operation.journal_entry_id is None
    assert operation.rejection_reason is RejectionReason.INSUFFICIENT_FUNDS
    assert operation.rejection_detail == "why"
