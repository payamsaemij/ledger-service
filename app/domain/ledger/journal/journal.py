"""The journal aggregate: entries and their immutable lines.

A posted entry is accounting EVIDENCE — it is never edited or deleted. A
mistake is corrected with a NEW entry that names the one it corrects and
says why: a reversal undoes an entry in full, an adjustment corrects part
of it. The entry is the transactional boundary: it is created valid
(balanced, positive lines, single currency) or not at all.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from typing import Self
from uuid import UUID

from app.domain.ledger.journal.exceptions import (
    AdjustmentOfReversalError,
    AdjustmentOutsideOriginalError,
    CorrectionReasonRequiredError,
    CorrectionRequesterRequiredError,
    JournalError,
    MixedCurrencyJournalError,
    ReversalOfReversalError,
    TooFewLinesError,
    UnbalancedJournalError,
    ZeroAmountLineError,
)
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money
from app.domain.ledger.value_objects.operation_id import OperationId


class PostingKind(str, Enum):
    """Which of the bank's operations a posted entry books.

    A reversal or an adjustment carries the kind of the entry it corrects.
    An entry that books none of them in particular — the capture of a hold,
    say — has none.
    """

    TRANSFER = "TRANSFER"
    EXTERNAL_TRANSFER = "EXTERNAL_TRANSFER"
    LOAN_DISBURSEMENT = "LOAN_DISBURSEMENT"
    LOAN_REPAYMENT = "LOAN_REPAYMENT"


@dataclass(frozen=True, slots=True)
class JournalLine:
    """One leg of an entry: which account, which side, how much (positive)."""

    account: AccountReference
    direction: Direction
    amount: Money

    def __post_init__(self) -> None:
        if not self.amount.is_positive():
            raise ZeroAmountLineError()

    def mirrored(self) -> JournalLine:
        """The same movement on the other side: what undoes this line."""
        return JournalLine(self.account, self.direction.opposite, self.amount)


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """A balanced, immutable set of lines posted under one operation id.

    Invariants (enforced at construction — an invalid entry cannot exist):
    - at least two lines, every amount strictly positive
    - all lines share one currency
    - total debits == total credits (per currency)
    - lines reference accounts BY VALUE (no cross-aggregate object refs)
    - a correction (a reversal or an adjustment) names exactly one earlier
      entry, and says why it was made and who asked for it
    - ``kind`` says which of the bank's operations the entry books, when it
      books one
    """

    entry_id: UUID
    operation_id: OperationId
    lines: tuple[JournalLine, ...]
    posted_at: datetime
    #: The entry this one reverses in full, when it is a reversal.
    reverses_entry_id: UUID | None = None
    #: The entry this one corrects, when it is an adjustment.
    adjusts_entry_id: UUID | None = None
    #: Why the correction was made, and who asked for it. A plain posting
    #: carries neither.
    reason: str | None = None
    requested_by: str | None = None
    #: Which of the bank's operations this entry books; ``None`` when it
    #: books none of them in particular.
    kind: PostingKind | None = None

    def __post_init__(self) -> None:
        if len(self.lines) < 2:
            raise TooFewLinesError(len(self.lines))
        currencies = {line.amount.currency for line in self.lines}
        if len(currencies) > 1:
            raise MixedCurrencyJournalError(currencies)

        debits: dict[object, int] = defaultdict(int)
        credits: dict[object, int] = defaultdict(int)
        for line in self.lines:
            if line.direction is Direction.DEBIT:
                debits[line.amount.currency] += line.amount.amount
            else:
                credits[line.amount.currency] += line.amount.amount
        for currency in currencies:
            if debits[currency] != credits[currency]:
                raise UnbalancedJournalError(
                    Money(debits[currency], currency),  # type: ignore[arg-type]
                    Money(credits[currency], currency),  # type: ignore[arg-type]
                )
        self._require_a_whole_correction()

    def _require_a_whole_correction(self) -> None:
        """A correction names one earlier entry and is justified; a plain posting is neither."""
        reverses, adjusts = self.reverses_entry_id, self.adjusts_entry_id
        if reverses is None and adjusts is None:
            if self.reason is not None or self.requested_by is not None:
                raise JournalError(
                    f"entry {self.entry_id} gives a reason for correcting an entry,"
                    " but corrects none"
                )
            return
        if reverses is not None and adjusts is not None:
            raise JournalError(f"entry {self.entry_id} cannot both reverse and adjust an entry")
        if self.entry_id in (reverses, adjusts):
            raise JournalError(f"entry {self.entry_id} cannot correct itself")
        if not self.reason or not self.reason.strip():
            raise CorrectionReasonRequiredError()
        if not self.requested_by or not self.requested_by.strip():
            raise CorrectionRequesterRequiredError()

    @property
    def is_reversal(self) -> bool:
        return self.reverses_entry_id is not None

    @property
    def is_adjustment(self) -> bool:
        return self.adjusts_entry_id is not None

    @classmethod
    def post(
        cls,
        operation_id: OperationId,
        lines: tuple[JournalLine, ...] | list[JournalLine],
        *,
        kind: PostingKind | None = None,
        entry_id: UUID | None = None,
        posted_at: datetime | None = None,
    ) -> Self:
        """Mint a posted entry; ids and timestamps default to fresh values.

        A plain posting. One that books one of the bank's operations says
        which (``kind``, see ``booking``). One that undoes or corrects an
        earlier entry is made with ``reverse`` or ``adjust``: they link it
        to that entry and make it say why it was made and who asked for it.
        """
        return cls(
            entry_id=entry_id or uuid.uuid4(),
            operation_id=operation_id,
            lines=tuple(lines),
            posted_at=posted_at or datetime.now(UTC),
            kind=kind,
        )

    @classmethod
    def reverse(
        cls,
        original: JournalEntry,
        operation_id: OperationId,
        *,
        reason: str,
        requested_by: str,
        entry_id: UUID | None = None,
        posted_at: datetime | None = None,
    ) -> Self:
        """The entry that undoes ``original`` in full.

        Every line is mirrored — the same account and amount on the other
        side, in the same order — so the reversal is balanced by
        construction and the original keeps its place in the history
        untouched. ``reason`` and ``requested_by`` say why it was reversed
        and who asked for it; they are kept with the entry forever. The
        reversal books the same operation as the entry it undoes.

        A reversal is never itself reversed: one that should not have been
        made is corrected by posting the original entry again.
        """
        if original.is_reversal:
            raise ReversalOfReversalError(original.entry_id)
        return cls(
            entry_id=entry_id or uuid.uuid4(),
            operation_id=operation_id,
            lines=tuple(line.mirrored() for line in original.lines),
            posted_at=posted_at or datetime.now(UTC),
            reverses_entry_id=original.entry_id,
            reason=_text_or_none(reason),
            requested_by=_text_or_none(requested_by),
            kind=original.kind,
        )

    @classmethod
    def adjust(
        cls,
        original: JournalEntry,
        operation_id: OperationId,
        lines: tuple[JournalLine, ...] | list[JournalLine],
        *,
        reason: str,
        requested_by: str,
        entry_id: UUID | None = None,
        posted_at: datetime | None = None,
    ) -> Self:
        """An entry that corrects ``original``: the caller's lines, on its accounts only.

        An adjustment can undo part of an entry, complete it or move an
        amount between the accounts the entry touched. It may not bring in
        an account the original never touched: that is a new posting, not
        a correction of this one. It books the same operation as the entry
        it corrects.
        """
        if original.is_reversal:
            raise AdjustmentOfReversalError(original.entry_id)
        touched = {line.account for line in original.lines}
        outside = sorted(str(line.account) for line in lines if line.account not in touched)
        if outside:
            raise AdjustmentOutsideOriginalError(original.entry_id, outside)
        return cls(
            entry_id=entry_id or uuid.uuid4(),
            operation_id=operation_id,
            lines=tuple(lines),
            posted_at=posted_at or datetime.now(UTC),
            adjusts_entry_id=original.entry_id,
            reason=_text_or_none(reason),
            requested_by=_text_or_none(requested_by),
            kind=original.kind,
        )

    def stamped(self, posted_at: datetime) -> Self:
        """The same entry, carrying the moment it was applied.

        The posting use case stamps the entry only once it holds the account
        locks, so ``posted_at`` orders entries the way their movements were
        actually applied — and a statement's running balances, which follow
        that order, are the balances the account really went through.
        """
        return replace(self, posted_at=posted_at)

    def totals(self) -> dict[tuple[Direction, object], int]:
        """Signed-side totals per (direction, currency)."""
        totals: dict[tuple[Direction, object], int] = defaultdict(int)
        for line in self.lines:
            totals[(line.direction, line.amount.currency)] += line.amount.amount
        return dict(totals)

    def debit_total(self) -> Money:
        currency = self.lines[0].amount.currency
        return Money(self.totals()[(Direction.DEBIT, currency)], currency)

    def credit_total(self) -> Money:
        currency = self.lines[0].amount.currency
        return Money(self.totals()[(Direction.CREDIT, currency)], currency)

    def signed_total(self) -> int:
        """Zero by invariant — the balance check in one number."""
        return sum(line.direction.sign * line.amount.amount for line in self.lines)

    def lines_for(self, account: AccountReference) -> tuple[JournalLine, ...]:
        return tuple(line for line in self.lines if line.account == account)


def _text_or_none(text: str | None) -> str | None:
    """Blank text is no text at all."""
    return text.strip() if text and text.strip() else None
