"""The journal aggregate: entries and their immutable lines.

A posted entry is accounting EVIDENCE — it is never edited or deleted;
corrections are new reversing entries (Issue 11). The entry is the
transactional boundary: it is created valid (balanced, positive lines,
single currency) or not at all.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Self
from uuid import UUID

from app.domain.ledger.journal.exceptions import (
    MixedCurrencyJournalError,
    TooFewLinesError,
    UnbalancedJournalError,
    ZeroAmountLineError,
)
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money
from app.domain.ledger.value_objects.operation_id import OperationId


@dataclass(frozen=True, slots=True)
class JournalLine:
    """One leg of an entry: which account, which side, how much (positive)."""

    account: AccountReference
    direction: Direction
    amount: Money

    def __post_init__(self) -> None:
        if not self.amount.is_positive():
            raise ZeroAmountLineError()


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """A balanced, immutable set of lines posted under one operation id.

    Invariants (enforced at construction — an invalid entry cannot exist):
    - at least two lines, every amount strictly positive
    - all lines share one currency
    - total debits == total credits (per currency)
    - lines reference accounts BY VALUE (no cross-aggregate object refs)
    """

    entry_id: UUID
    operation_id: OperationId
    lines: tuple[JournalLine, ...]
    posted_at: datetime
    reverses_entry_id: UUID | None = None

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

    @classmethod
    def post(
        cls,
        operation_id: OperationId,
        lines: tuple[JournalLine, ...] | list[JournalLine],
        *,
        reverses_entry_id: UUID | None = None,
        entry_id: UUID | None = None,
        posted_at: datetime | None = None,
    ) -> Self:
        """Mint a posted entry; ids and timestamps default to fresh values."""
        return cls(
            entry_id=entry_id or uuid.uuid4(),
            operation_id=operation_id,
            lines=tuple(lines),
            posted_at=posted_at or datetime.now(UTC),
            reverses_entry_id=reverses_entry_id,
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
