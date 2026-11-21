"""Journal aggregate rules — the accounting core, pure unit tests."""

from uuid import uuid4

import pytest

from app.domain.ledger import (
    AccountReference,
    Currency,
    Direction,
    JournalEntry,
    JournalLine,
    Money,
    OperationId,
    TooFewLinesError,
    UnbalancedJournalError,
    ZeroAmountLineError,
)


def _line(account: str, direction: Direction, amount: int) -> JournalLine:
    return JournalLine(AccountReference(account), direction, Money(amount, Currency.IRR))


def _operation() -> OperationId:
    return OperationId(f"{uuid4()}:execute")


def test_balanced_transfer_with_fee_posts() -> None:
    entry = JournalEntry.post(
        _operation(),
        [
            _line("901019700101123456", Direction.DEBIT, 5_025_000),
            _line("902019850522678907", Direction.CREDIT, 5_000_000),
            _line("FEE-INCOME", Direction.CREDIT, 25_000),
        ],
    )
    assert entry.debit_total() == Money(5_025_000, Currency.IRR)
    assert entry.credit_total() == Money(5_025_000, Currency.IRR)
    assert entry.signed_total() == 0


def test_entry_is_immutable() -> None:
    entry = JournalEntry.post(
        _operation(),
        [_line("A", Direction.DEBIT, 10), _line("B", Direction.CREDIT, 10)],
    )
    with pytest.raises(AttributeError):
        entry.lines = ()  # type: ignore[misc]


def test_rejects_single_line() -> None:
    with pytest.raises(TooFewLinesError):
        JournalEntry.post(_operation(), [_line("A", Direction.DEBIT, 10)])


def test_rejects_unbalanced_entry_with_totals() -> None:
    with pytest.raises(UnbalancedJournalError) as exc_info:
        JournalEntry.post(
            _operation(),
            [
                _line("A", Direction.DEBIT, 100),
                _line("B", Direction.CREDIT, 90),
            ],
        )
    assert exc_info.value.debits.amount == 100
    assert exc_info.value.credits.amount == 90


def test_rejects_zero_amount_line() -> None:
    with pytest.raises(ZeroAmountLineError):
        JournalLine(AccountReference("A"), Direction.DEBIT, Money(0, Currency.IRR))


def test_reversal_link_is_carried() -> None:
    original = JournalEntry.post(
        _operation(),
        [_line("A", Direction.DEBIT, 10), _line("B", Direction.CREDIT, 10)],
    )
    reversal = JournalEntry.post(
        OperationId("fixed-op:reverse"),
        [_line("B", Direction.DEBIT, 10), _line("A", Direction.CREDIT, 10)],
        reverses_entry_id=original.entry_id,
    )
    assert reversal.reverses_entry_id == original.entry_id
    assert reversal.signed_total() == 0


def test_lines_for_filters_by_account() -> None:
    entry = JournalEntry.post(
        _operation(),
        [
            _line("A", Direction.DEBIT, 10),
            _line("B", Direction.CREDIT, 7),
            _line("B", Direction.CREDIT, 3),
        ],
    )
    assert len(entry.lines_for(AccountReference("B"))) == 2
    assert len(entry.lines_for(AccountReference("A"))) == 1
