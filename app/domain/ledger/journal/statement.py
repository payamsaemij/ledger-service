"""The statement: an account's journal lines as a reader sees them.

A statement is not a new source of truth — it is the journal, read one
account at a time, newest first. Everything here is a read model over the
journal: nothing in it is stored, and nothing in it can change a balance.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money
from app.domain.ledger.value_objects.operation_id import OperationId

#: Where a line sits in its account's statement: posting time, then the
#: entry, then the position inside the entry. The order is total, so every
#: line has exactly one place however many postings ran at once.
StatementKey = tuple[datetime, UUID, int]


@dataclass(frozen=True, slots=True)
class StatementLine:
    """One line of the journal as a statement shows it.

    The line together with the entry it belongs to: what it did to the
    account, when, and under which operation.
    """

    entry_id: UUID
    line_no: int
    posted_at: datetime
    operation_id: OperationId
    account: AccountReference
    direction: Direction
    amount: Money
    reverses_entry_id: UUID | None = None

    @property
    def key(self) -> StatementKey:
        """This line's place in the statement (the cursor a reader continues from)."""
        return (self.posted_at, self.entry_id, self.line_no)


@dataclass(frozen=True, slots=True)
class StatementSlice:
    """What the journal returns for one page of a statement.

    ``lines`` are the account's lines that come after ``before`` in
    statement order, at most ``limit`` of them. ``balance_after`` maps each
    entry that has a line on the page to the account's balance right after
    that WHOLE entry — an entry's lines are applied together, netted, so
    that is the balance every one of its lines was left with, whether or
    not all of them fit on the page.

    Lines and balances come from ONE read, so they describe the same
    moment: a posting that commits in between can never make the page's
    balances include a line the page does not show. The mapping is empty
    when there are no lines.
    """

    lines: tuple[StatementLine, ...]
    balance_after: Mapping[UUID, int]

    @property
    def first_key(self) -> StatementKey | None:
        return None if not self.lines else self.lines[0].key
