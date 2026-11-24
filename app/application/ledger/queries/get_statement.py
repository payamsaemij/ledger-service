"""Reads one page of an account's statement.

How a statement page gets its balances (the part worth understanding):
the journal returns one page together with the account's balance right
after the page's newest line (``StatementSlice``), both from a single read.
Every line's own ``balance_after`` then follows by walking down the page,
subtracting each movement from the balance above it — so the page's
numbers always add up, and always describe the same moment.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from app.application.ledger.ports import UnitOfWork
from app.application.ledger.queries.statement_cursor import decode_cursor, encode_cursor
from app.domain.ledger import (
    AccountNotProvisionedError,
    AccountReference,
    StatementLine,
    net_movement,
)

#: Page sizes a caller may ask for.
STATEMENT_DEFAULT_LIMIT = 20
STATEMENT_MAX_LIMIT = 100



@dataclass(frozen=True, slots=True)
class StatementRow:
    """One line of a statement page, with the balance it left behind."""

    line: StatementLine
    balance_after: int


@dataclass(frozen=True, slots=True)
class StatementPage:
    """One page of an account's statement, newest first.

    ``opening_balance`` is the balance before the page's oldest line and
    ``closing_balance`` the balance after its newest line, so
    ``opening + the page's movements == closing`` always holds. Both are
    ``None`` for an empty page, which carries no balance information.
    ``next_cursor`` is ``None`` when the page reached the beginning of the
    account's history.
    """

    account: AccountReference
    currency: str
    normal_balance: str
    rows: tuple[StatementRow, ...]
    next_cursor: str | None
    opening_balance: int | None
    closing_balance: int | None


class GetStatementHandler:
    """Reads one page of an account's statement."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(
        self,
        reference: AccountReference,
        limit: int = STATEMENT_DEFAULT_LIMIT,
        *,
        cursor: str | None = None,
    ) -> StatementPage:
        if not 1 <= limit <= STATEMENT_MAX_LIMIT:
            raise ValueError(
                f"limit must be between 1 and {STATEMENT_MAX_LIMIT}, got {limit}"
            )
        before = decode_cursor(cursor) if cursor is not None else None

        with self._uow as uow:
            account = uow.accounts.get(reference)
            if account is None:
                uow.rollback()
                raise AccountNotProvisionedError(str(reference))
            # One line more than the page size: its presence tells whether a
            # next page exists without counting the whole history.
            slice_ = uow.journal.statement_slice(reference, before=before, limit=limit + 1)
            uow.rollback()

        page = slice_.lines[:limit]
        if not page:
            return StatementPage(
                account=account.reference,
                currency=account.currency.value,
                normal_balance=account.normal_balance.value,
                rows=(),
                next_cursor=None,
                opening_balance=None,
                closing_balance=None,
            )

        # An entry's lines are applied together, netted, so every line shows
        # the balance after its WHOLE entry — the journal gives that balance
        # per entry, whatever part of the entry fits on the page.
        balances = slice_.balance_after
        rows = tuple(
            StatementRow(line=line, balance_after=balances[line.entry_id]) for line in page
        )
        closing = balances[page[0].entry_id]  # after the page's newest entry
        # The opening balance is the one before the page's oldest entry:
        # its balance minus its whole movement — known only when all of that
        # entry's lines are on the page. (The slice fetched one line more
        # than the page; if that line belongs to the oldest entry, the entry
        # continues on the next page.)
        oldest = groups_last(page)
        oldest_is_whole = not (
            len(slice_.lines) > limit and slice_.lines[limit].entry_id == oldest[0].entry_id
        )
        opening = (
            balances[oldest[0].entry_id] - net_movement(account.normal_balance, oldest)
            if oldest_is_whole
            else None
        )

        has_more = len(slice_.lines) > limit
        return StatementPage(
            account=account.reference,
            currency=account.currency.value,
            normal_balance=account.normal_balance.value,
            rows=tuple(rows),
            next_cursor=encode_cursor(page[-1].key) if has_more else None,
            opening_balance=opening,
            closing_balance=closing,
        )


def groups_last(lines: Sequence[StatementLine]) -> list[StatementLine]:
    """The lines of the OLDEST entry on a page (its last consecutive group)."""
    last_entry = lines[-1].entry_id
    return [line for line in lines if line.entry_id == last_entry]
