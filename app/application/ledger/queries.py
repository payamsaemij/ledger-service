"""Read-side use cases: an account, its balance and its statement.

Queries never lock and never write. Each one opens a unit of work only to
read, and leaves it without committing.

How a statement page gets its balances (the part worth understanding):
the journal returns one page together with the account's balance right
after the page's newest line (``StatementSlice``), both from a single read.
Every line's own ``balance_after`` then follows by walking down the page,
subtracting each movement from the balance above it — so the page's
numbers always add up, and always describe the same moment.
"""

import base64
import binascii
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import (
    AccountNotProvisionedError,
    AccountReference,
    LedgerAccount,
    Reservation,
    ReservationNotFoundError,
    StatementKey,
    StatementLine,
    net_movement,
)

#: Page sizes a caller may ask for.
STATEMENT_DEFAULT_LIMIT = 20
STATEMENT_MAX_LIMIT = 100


class InvalidStatementCursorError(ValueError):
    """The cursor is not one this service issued (or not a cursor at all)."""


@dataclass(frozen=True, slots=True)
class AccountBalance:
    """What an account holds at the moment of the read."""

    account: AccountReference
    currency: str
    balance: int
    reserved: int
    available_balance: int
    status: str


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


class GetAccountHandler:
    """Reads one account."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(self, reference: AccountReference) -> LedgerAccount:
        with self._uow as uow:
            account = uow.accounts.get(reference)
            uow.rollback()
        if account is None:
            raise AccountNotProvisionedError(str(reference))
        return account


class GetBalanceHandler:
    """Reads an account's balance."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(self, reference: AccountReference) -> AccountBalance:
        account = GetAccountHandler(self._uow).handle(reference)
        return AccountBalance(
            account=account.reference,
            currency=account.currency.value,
            balance=account.balance.amount,
            reserved=account.reserved.amount,
            available_balance=account.available_balance.amount,
            status=account.status.value,
        )


class GetReservationHandler:
    """Reads one reservation."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(self, reservation_id: UUID) -> Reservation:
        with self._uow as uow:
            reservation = uow.reservations.get(reservation_id)
            uow.rollback()
        if reservation is None:
            raise ReservationNotFoundError(reservation_id)
        return reservation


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


# --- the cursor ---------------------------------------------------------------
#
# Opaque to callers, but nothing secret: the key of the last line of a page,
# so the next page can ask for "everything strictly older than this".


def encode_cursor(key: StatementKey) -> str:
    posted_at, entry_id, line_no = key
    payload = json.dumps([posted_at.astimezone(UTC).isoformat(), entry_id.hex, line_no])
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def decode_cursor(cursor: str) -> StatementKey:
    try:
        payload = base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True)
        posted_at, entry_id_hex, line_no = json.loads(payload.decode("utf-8"))
        if not isinstance(posted_at, str) or not isinstance(entry_id_hex, str):
            raise TypeError("cursor fields are not strings")
        if not isinstance(line_no, int) or isinstance(line_no, bool):
            raise TypeError("cursor line number is not an integer")
        moment = datetime.fromisoformat(posted_at)
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("cursor timestamp is not timezone-aware")
        key = (moment.astimezone(UTC), UUID(hex=entry_id_hex), line_no)
    except (ValueError, TypeError, binascii.Error, UnicodeError) as error:
        raise InvalidStatementCursorError("not a valid statement cursor") from error
    if key[2] < 1:
        raise InvalidStatementCursorError("not a valid statement cursor")
    return key
