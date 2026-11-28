"""Reversals — the correction that undoes a posted entry in full (pure unit tests)."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.domain.ledger import (
    AccountReference,
    CorrectionReasonRequiredError,
    CorrectionRequesterRequiredError,
    Currency,
    Direction,
    JournalEntry,
    JournalError,
    JournalLine,
    Money,
    OperationId,
    PostingKind,
    ReversalOfReversalError,
)

ALICE, BOB, FEE = "901019700101123456", "902019850522678907", "FEE-INCOME"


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


def _reverse(original: JournalEntry, operation_id: str = "op:reverse", **overrides) -> JournalEntry:
    fields = {"reason": "sent twice", "requested_by": "transfer-service"}
    return JournalEntry.reverse(original, OperationId(operation_id), **{**fields, **overrides})


def _movement_of(entry: JournalEntry) -> dict[str, int]:
    """What an entry does to each account, side by side (debit +, credit -)."""
    movement: dict[str, int] = {}
    for line in entry.lines:
        movement[str(line.account)] = movement.get(str(line.account), 0) + line.direction.sign * line.amount.amount
    return movement


def test_a_mirrored_line_is_the_same_movement_on_the_other_side() -> None:
    line = _line(ALICE, Direction.DEBIT, 125)

    mirrored = line.mirrored()

    assert (mirrored.account, mirrored.direction, mirrored.amount) == (
        line.account,
        Direction.CREDIT,
        line.amount,
    )


def test_the_reversal_mirrors_every_line_in_the_same_order() -> None:
    original = _transfer()

    reversal = _reverse(original)

    assert [
        (line.account, line.direction, line.amount) for line in reversal.lines
    ] == [
        (original.lines[0].account, Direction.CREDIT, original.lines[0].amount),
        (original.lines[1].account, Direction.DEBIT, original.lines[1].amount),
        (original.lines[2].account, Direction.DEBIT, original.lines[2].amount),
    ]


def test_the_reversal_is_balanced_and_undoes_the_original_exactly() -> None:
    original = _transfer()

    reversal = _reverse(original)

    assert reversal.debit_total() == reversal.credit_total() == Money(125, Currency.IRR)
    assert reversal.signed_total() == 0
    undone = {account: _movement_of(original)[account] + _movement_of(reversal)[account] for account in (ALICE, BOB, FEE)}
    assert undone == {ALICE: 0, BOB: 0, FEE: 0}


def test_the_reversal_names_the_entry_it_undoes_and_says_why() -> None:
    original = _transfer()

    reversal = _reverse(original, "op:reverse", reason="  sent twice ", requested_by=" operator-7 ")

    assert reversal.reverses_entry_id == original.entry_id
    assert reversal.operation_id == OperationId("op:reverse")
    assert (reversal.reason, reversal.requested_by) == ("sent twice", "operator-7")  # trimmed
    assert reversal.is_reversal is True
    assert reversal.is_adjustment is False
    assert reversal.adjusts_entry_id is None


def test_the_original_is_left_exactly_as_it_was() -> None:
    original = _transfer()
    before = (original.entry_id, original.lines, original.posted_at, original.is_reversal)

    _reverse(original)

    assert (original.entry_id, original.lines, original.posted_at, original.is_reversal) == before


@pytest.mark.parametrize("reason", ["", "   ", "\t\n", None])
def test_a_reversal_without_a_reason_cannot_exist(reason) -> None:
    with pytest.raises(CorrectionReasonRequiredError):
        _reverse(_transfer(), reason=reason)


@pytest.mark.parametrize("requested_by", ["", "   ", None])
def test_a_reversal_no_one_asked_for_cannot_exist(requested_by) -> None:
    with pytest.raises(CorrectionRequesterRequiredError):
        _reverse(_transfer(), requested_by=requested_by)


def test_a_reversal_is_never_reversed() -> None:
    reversal = _reverse(_transfer())

    with pytest.raises(ReversalOfReversalError) as exc_info:
        _reverse(reversal)

    assert exc_info.value.args[0].startswith(f"entry {reversal.entry_id} is itself a reversal")


def test_a_reversal_cannot_be_posted_by_hand() -> None:
    """Only ``reverse`` makes a reversal: it mirrors the original itself, so a
    caller can neither choose other lines nor leave out the reason."""
    original = _transfer()

    with pytest.raises(TypeError):
        JournalEntry.post(  # type: ignore[call-arg]
            OperationId("op:reverse"),
            [_line(BOB, Direction.DEBIT, 100), _line(ALICE, Direction.CREDIT, 100)],
            reverses_entry_id=original.entry_id,
        )


@pytest.mark.parametrize(
    ("reverses", "adjusts", "reason", "requested_by"),
    [
        (True, True, "why", "who"),  # an entry cannot both reverse and adjust
        (True, False, None, "who"),  # a reversal without a reason
        (True, False, "why", None),  # a reversal no one asked for
        (False, True, None, "who"),  # an adjustment without a reason
        (False, True, "why", None),  # an adjustment no one asked for
    ],
)
def test_an_entry_that_claims_a_correction_must_be_a_whole_one(
    reverses, adjusts, reason, requested_by
) -> None:
    other = uuid4()

    with pytest.raises(JournalError):
        JournalEntry(
            entry_id=uuid4(),
            operation_id=OperationId("op:1"),
            lines=[
                _line(ALICE, Direction.DEBIT, 125),
                _line(BOB, Direction.CREDIT, 100),
                _line(FEE, Direction.CREDIT, 25),
            ],
            posted_at=datetime.now(UTC),
            reverses_entry_id=other if reverses else None,
            adjusts_entry_id=other if adjusts else None,
            reason=reason,
            requested_by=requested_by,
        )


def test_a_plain_posting_carries_no_correction_reason() -> None:
    with pytest.raises(JournalError, match="corrects none"):
        JournalEntry(
            entry_id=uuid4(),
            operation_id=OperationId("op:1"),
            lines=[_line(ALICE, Direction.DEBIT, 10), _line(BOB, Direction.CREDIT, 10)],
            posted_at=datetime.now(UTC),
            reason="a reason without a correction",
        )


def test_an_entry_cannot_correct_itself() -> None:
    entry_id = uuid4()

    with pytest.raises(JournalError, match="cannot correct itself"):
        JournalEntry(
            entry_id=entry_id,
            operation_id=OperationId("op:1"),
            lines=[_line(ALICE, Direction.DEBIT, 10), _line(BOB, Direction.CREDIT, 10)],
            posted_at=datetime.now(UTC),
            reverses_entry_id=entry_id,
            reason="why",
            requested_by="who",
        )


def test_a_reversal_books_the_same_operation_as_the_entry_it_undoes() -> None:
    transfer = JournalEntry.post(
        OperationId("t:execute"),
        _transfer().lines,
        kind=PostingKind.TRANSFER,
    )

    reversal = JournalEntry.reverse(
        transfer, OperationId("t:reverse"), reason="sent twice", requested_by="ops"
    )
    untyped = JournalEntry.reverse(
        _transfer(), OperationId("u:reverse"), reason="sent twice", requested_by="ops"
    )

    assert reversal.kind is PostingKind.TRANSFER
    assert untyped.kind is None  # an entry that books no operation undoes to no operation


def test_stamping_keeps_the_correction() -> None:
    reversal = _reverse(_transfer())
    applied_at = datetime(2026, 1, 1, 12, 0, 5, tzinfo=UTC)

    stamped = reversal.stamped(applied_at)

    assert stamped.posted_at == applied_at
    assert (stamped.reverses_entry_id, stamped.reason, stamped.requested_by) == (
        reversal.reverses_entry_id,
        reversal.reason,
        reversal.requested_by,
    )
