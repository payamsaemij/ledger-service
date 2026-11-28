"""Adjustments — the controlled correction of a posted entry (pure unit tests)."""

from uuid import uuid4

import pytest

from app.domain.ledger import (
    AccountReference,
    AdjustmentOfReversalError,
    AdjustmentOutsideOriginalError,
    CorrectionReasonRequiredError,
    CorrectionRequesterRequiredError,
    Currency,
    Direction,
    JournalEntry,
    JournalLine,
    Money,
    OperationId,
    PostingKind,
    RequestFingerprint,
    TooFewLinesError,
    UnbalancedJournalError,
)

ALICE, BOB, FEE, CASH = "901019700101123456", "902019850522678907", "FEE-INCOME", "CASH"


def _line(account: str, direction: Direction, amount: int) -> JournalLine:
    return JournalLine(AccountReference(account), direction, Money(amount, Currency.IRR))


def _transfer() -> JournalEntry:
    """Alice pays Bob 100 and a fee of 25."""
    return JournalEntry.post(
        OperationId(f"{uuid4()}:execute"),
        [
            _line(ALICE, Direction.DEBIT, 125),
            _line(BOB, Direction.CREDIT, 100),
            _line(FEE, Direction.CREDIT, 25),
        ],
    )


def _adjust(original: JournalEntry, *lines: JournalLine, operation_id: str = "op:adjust", **overrides):
    fields = {"reason": "the fee was waived", "requested_by": "back-office"}
    return JournalEntry.adjust(
        original, OperationId(operation_id), list(lines), **{**fields, **overrides}
    )


def _waive_the_fee() -> tuple[JournalLine, JournalLine]:
    """Give Alice the fee back, out of fee income."""
    return _line(ALICE, Direction.CREDIT, 25), _line(FEE, Direction.DEBIT, 25)


def test_an_adjustment_keeps_the_caller_lines_and_names_the_entry_it_corrects() -> None:
    original = _transfer()

    adjustment = _adjust(original, *_waive_the_fee(), reason=" the fee was waived ", requested_by=" operator-7 ")

    assert [(line.account, line.direction, line.amount) for line in adjustment.lines] == [
        (line.account, line.direction, line.amount) for line in _waive_the_fee()
    ]
    assert adjustment.adjusts_entry_id == original.entry_id
    assert adjustment.operation_id == OperationId("op:adjust")
    assert (adjustment.reason, adjustment.requested_by) == ("the fee was waived", "operator-7")
    assert adjustment.is_adjustment is True
    assert adjustment.is_reversal is False
    assert adjustment.reverses_entry_id is None


def test_an_adjustment_can_undo_part_of_an_entry() -> None:
    """Bob is given 20 of the 100 back: Alice is refunded 20 of what she paid."""
    original = _transfer()

    adjustment = _adjust(original, _line(BOB, Direction.DEBIT, 20), _line(ALICE, Direction.CREDIT, 20))

    assert adjustment.signed_total() == 0
    assert adjustment.debit_total() == Money(20, Currency.IRR)


def test_an_adjustment_may_only_touch_the_accounts_of_its_original() -> None:
    """Bringing in an account the original never touched is a new posting, not
    a correction of that entry."""
    original = _transfer()

    with pytest.raises(AdjustmentOutsideOriginalError) as exc_info:
        _adjust(original, _line(ALICE, Direction.CREDIT, 10), _line(CASH, Direction.DEBIT, 10))

    assert exc_info.value.accounts == [CASH]
    assert str(original.entry_id) in str(exc_info.value)


def test_every_account_outside_the_original_is_named() -> None:
    with pytest.raises(AdjustmentOutsideOriginalError) as exc_info:
        _adjust(
            _transfer(),
            _line(ALICE, Direction.CREDIT, 10),
            _line("903000000000000001", Direction.DEBIT, 4),
            _line(CASH, Direction.DEBIT, 6),
        )

    assert exc_info.value.accounts == sorted(["903000000000000001", CASH])


def test_an_adjustment_is_balanced_like_any_other_entry() -> None:
    original = _transfer()

    with pytest.raises(UnbalancedJournalError):
        _adjust(original, _line(ALICE, Direction.CREDIT, 25), _line(FEE, Direction.DEBIT, 20))
    with pytest.raises(TooFewLinesError):
        _adjust(original, _line(ALICE, Direction.CREDIT, 25))


@pytest.mark.parametrize("field", ["reason", "requested_by"])
@pytest.mark.parametrize("blank", ["", "   ", None])
def test_an_adjustment_says_why_it_was_made_and_who_asked_for_it(field, blank) -> None:
    expected = CorrectionReasonRequiredError if field == "reason" else CorrectionRequesterRequiredError

    with pytest.raises(expected):
        _adjust(_transfer(), *_waive_the_fee(), **{field: blank})


def test_a_reversal_cannot_be_adjusted() -> None:
    original = _transfer()
    reversal = JournalEntry.reverse(original, OperationId("op:reverse"), reason="sent twice", requested_by="ops")

    with pytest.raises(AdjustmentOfReversalError):
        _adjust(reversal, *_waive_the_fee())


def test_an_adjustment_books_the_same_operation_as_the_entry_it_corrects() -> None:
    transfer = JournalEntry.post(
        OperationId("t:execute"), _transfer().lines, kind=PostingKind.TRANSFER
    )

    adjustment = JournalEntry.adjust(
        transfer,
        OperationId("t:adjust"),
        list(_waive_the_fee()),
        reason="the fee was waived",
        requested_by="ops",
    )

    assert adjustment.kind is PostingKind.TRANSFER


def test_an_adjustment_can_correct_an_earlier_adjustment() -> None:
    """Correcting a correction is a correction like any other."""
    first = _adjust(_transfer(), *_waive_the_fee())

    second = _adjust(first, _line(ALICE, Direction.DEBIT, 25), _line(FEE, Direction.CREDIT, 25))

    assert second.adjusts_entry_id == first.entry_id
    assert second.is_adjustment is True


class TestTheFingerprintOfACorrection:
    def test_a_reversal_s_is_decided_by_its_target_alone(self) -> None:
        first = RequestFingerprint.of_reversal(OperationId("t1:execute"))

        assert first == RequestFingerprint.of_reversal(OperationId("t1:execute"))
        assert first != RequestFingerprint.of_reversal(OperationId("t2:execute"))

    def test_an_adjustment_s_follows_its_target_and_its_lines(self) -> None:
        target = OperationId("t1:execute")
        lines = list(_waive_the_fee())

        assert RequestFingerprint.of_adjustment(target, lines) == RequestFingerprint.of_adjustment(
            target, reversed(lines)
        )
        assert RequestFingerprint.of_adjustment(target, lines) != RequestFingerprint.of_adjustment(
            OperationId("t2:execute"), lines
        )
        assert RequestFingerprint.of_adjustment(target, lines) != RequestFingerprint.of_adjustment(
            target, [_line(ALICE, Direction.CREDIT, 20), _line(FEE, Direction.DEBIT, 20)]
        )
