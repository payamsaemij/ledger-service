"""The statement against real PostgreSQL.

These tests pin down what an account's statement must guarantee: a total
order (newest first, however many lines share a posting time), pages that
continue exactly where the previous one ended (nothing skipped, nothing
repeated — even while postings keep arriving), and running balances that
are the balances the postings actually produced.

Every world starts with all accounts at zero and money only arrives
through the postings the test itself makes, so what the statement must
show can be read straight off the test:

    deposit 1,000                  ->  line "CREDIT 1000", balance 1,000
    withdraw 100, 200, 300, 400    ->  balances 900, 700, 400, 0
"""

import pytest
from sqlalchemy import select, text

from app.application.ledger.post_journal import (
    PostingVerdict,
    PostJournalCommand,
    PostJournalHandler,
)
from app.application.ledger.queries import (
    GetStatementHandler,
    InvalidStatementCursorError,
    encode_cursor,
)
from app.domain.ledger import AccountNotProvisionedError, AccountReference, Direction
from app.infrastructure.db.models.account import LedgerAccountModel
from app.infrastructure.db.models.journal import JournalEntryModel, JournalLineModel
from tests.support.database import balance
from tests.support.ledger import ALICE, BOB, CASH, line, operation
from tests.support.world import open_world

#: Alice's statement for the scenario above, newest first:
#: (direction, amount, balance right after the line).
HISTORY = [
    ("DEBIT", 400, 0),
    ("DEBIT", 300, 400),
    ("DEBIT", 200, 700),
    ("DEBIT", 100, 900),
    ("CREDIT", 1_000, 1_000),
]


def _post(uow_factory, lines) -> PostingVerdict:
    command = PostJournalCommand(operation(), lines)
    return PostJournalHandler(uow_factory()).handle(command).verdict


def _deposit(uow_factory, amount: int) -> None:
    _post(uow_factory, (line(CASH, Direction.DEBIT, amount), line(ALICE, Direction.CREDIT, amount)))


def _withdraw(uow_factory, amount: int) -> PostingVerdict:
    return _post(
        uow_factory, (line(ALICE, Direction.DEBIT, amount), line(CASH, Direction.CREDIT, amount))
    )


def _history(uow_factory) -> None:
    """Post the scenario of the module docstring."""
    _deposit(uow_factory, 1_000)
    for amount in (100, 200, 300, 400):
        _withdraw(uow_factory, amount)


def _statement(uow_factory, limit=20, cursor=None):
    return GetStatementHandler(uow_factory()).handle(ALICE, limit, cursor=cursor)


#: No statement in this module has more lines than this; a walk that needs
#: more pages than that is stuck (a cursor that does not advance).
MAX_PAGES = 50


def _walk(uow_factory, limit):
    """All of Alice's statement by following the cursors: the rows and the pages."""
    rows, pages, cursor = [], [], None
    for _ in range(MAX_PAGES):
        page = _statement(uow_factory, limit, cursor)
        rows.extend(page.rows)
        pages.append(page)
        if page.next_cursor is None:
            return rows, pages
        cursor = page.next_cursor
    raise AssertionError(f"the statement never ended within {MAX_PAGES} pages")


def _shown(rows) -> list[tuple[str, int, int]]:
    return [(r.line.direction.value, r.line.amount.amount, r.balance_after) for r in rows]


def _movement(statement_line) -> int:
    """What the line did to Alice (a credit-normal account)."""
    sign = 1 if statement_line.direction is Direction.CREDIT else -1
    return sign * statement_line.amount.amount


class TestOrder:
    def test_lines_come_newest_first_with_the_balance_each_one_left(self, uow_factory, engine):
        open_world(uow_factory, {})
        _history(uow_factory)

        page = _statement(uow_factory)

        assert _shown(page.rows) == HISTORY
        assert all(r.line.account == ALICE for r in page.rows)
        assert len({r.line.operation_id for r in page.rows}) == 5  # five separate entries
        # closing: the balance after the newest line. opening: the balance before
        # the oldest one — zero, because the account started there.
        assert (page.opening_balance, page.closing_balance) == (0, 0)
        assert page.opening_balance + sum(_movement(r.line) for r in page.rows) == page.closing_balance
        assert balance(engine, ALICE) == 0  # the stored balance IS the closing balance  # the stored balance agrees with the last line

    def test_the_lines_of_one_entry_are_ordered_by_position_and_share_one_balance(
        self, uow_factory
    ):
        """An entry may touch one account twice: both lines stay adjacent and
        carry the same balance, because the account applies them netted."""
        open_world(uow_factory, {})
        _post(
            uow_factory,
            (
                line(CASH, Direction.DEBIT, 200),
                line(ALICE, Direction.DEBIT, 500),
                line(ALICE, Direction.CREDIT, 600),
                line(BOB, Direction.CREDIT, 100),
            ),
        )  # debits 700 = credits 700; Alice: -500 + 600 = +100

        page = _statement(uow_factory)

        assert _shown(page.rows) == [("CREDIT", 600, 100), ("DEBIT", 500, 100)]
        assert page.rows[0].line.entry_id == page.rows[1].line.entry_id
        # The entry moved Alice by its NET (+100), not line by line: the
        # page opens on the balance before the whole entry.
        assert (page.opening_balance, page.closing_balance) == (0, 100)

    def test_an_entry_split_across_a_page_boundary_keeps_the_next_page_right(
        self, uow_factory
    ):
        """The movement of an entry may be split over two pages; what a page
        subtracts must be the movement of the WHOLE entry, or the page after
        it opens on the wrong balance."""
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000)  # line A: CREDIT 1,000 -> 1,000
        _post(
            uow_factory,
            (
                line(CASH, Direction.DEBIT, 200),
                line(ALICE, Direction.DEBIT, 500),  # line B1
                line(ALICE, Direction.CREDIT, 600),  # line B2 (same entry: net +100)
                line(BOB, Direction.CREDIT, 100),
            ),
        )
        first = _statement(uow_factory, limit=1)  # [B2]
        second = _statement(uow_factory, limit=1, cursor=first.next_cursor)  # [B1]
        third = _statement(uow_factory, limit=1, cursor=second.next_cursor)  # [A]

        assert _shown(first.rows) == [("CREDIT", 600, 1_100)]
        assert _shown(second.rows) == [("DEBIT", 500, 1_100)]
        assert _shown(third.rows) == [("CREDIT", 1_000, 1_000)]
        # Each page's top is derived from the journal independently, so each
        # page is right on its own even though the entry straddles pages 1-2.
        assert first.closing_balance == second.closing_balance == 1_100
        assert third.closing_balance == 1_000

    def test_a_page_opens_before_the_whole_of_the_oldest_entry_on_it(self, uow_factory):
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000)
        _post(
            uow_factory,
            (
                line(CASH, Direction.DEBIT, 200),
                line(ALICE, Direction.DEBIT, 500),
                line(ALICE, Direction.CREDIT, 600),
                line(BOB, Direction.CREDIT, 100),
            ),
        )
        _withdraw(uow_factory, 50)  # newest: 1,100 -> 1,050

        page = _statement(uow_factory, limit=3)  # all three lines

        # Newest first: withdrawal, then the entry's two lines. Opening is
        # the balance before the WHOLE oldest entry (1,000 - 0 = 1,000):
        # subtracting only one of its lines would give the wrong number.
        assert (page.opening_balance, page.closing_balance) == (1_000, 1_050)


class TestPaging:
    def test_a_full_page_ends_with_a_cursor_while_more_lines_remain(self, uow_factory):
        open_world(uow_factory, {})
        _history(uow_factory)

        first = _statement(uow_factory, limit=3)

        assert _shown(first.rows) == HISTORY[:3]
        assert first.next_cursor is not None
        last = _statement(uow_factory, limit=3, cursor=first.next_cursor)
        assert _shown(last.rows) == HISTORY[3:]
        assert last.next_cursor is None  # the beginning of the history

    def test_a_last_page_that_is_exactly_full_has_no_cursor(self, uow_factory):
        open_world(uow_factory, {})
        _history(uow_factory)

        page = _statement(uow_factory, limit=5)

        assert _shown(page.rows) == HISTORY and page.next_cursor is None

    @pytest.mark.parametrize("limit", [1, 2, 3, 4, 5, 20])
    def test_every_line_appears_exactly_once_whatever_the_page_size(self, uow_factory, limit):
        open_world(uow_factory, {})
        _history(uow_factory)

        rows, pages = _walk(uow_factory, limit)

        assert _shown(rows) == HISTORY  # nothing lost, nothing twice, in order
        assert len(pages) == -(-5 // limit)

    def test_a_posting_that_lands_between_two_pages_shifts_nothing(self, uow_factory, engine):
        open_world(uow_factory, {})
        _history(uow_factory)
        first = _statement(uow_factory, limit=2)

        _deposit(uow_factory, 9_999)  # lands while the reader is between pages
        assert balance(engine, ALICE) == 9_999

        rows, cursor = [], first.next_cursor
        for _ in range(MAX_PAGES):
            page = _statement(uow_factory, 2, cursor)
            rows.extend(page.rows)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        else:
            raise AssertionError("the statement never ended")

        # The reader still sees exactly the five lines the walk started with.
        assert _shown(first.rows) + _shown(rows) == HISTORY
        # ... and the first page still describes the moment it was read:
        # its top is still the balance after its own newest line, not 9,999.
        assert first.closing_balance == 0


    def test_when_the_oldest_entry_continues_on_the_next_page_the_opening_is_unknown(
        self, uow_factory
    ):
        """The page's opening balance is the balance before its oldest
        entry. When that entry is cut off by the page boundary, its whole
        movement is not on the page — so the page says so (``None``) rather
        than reporting a number that leaves lines out."""
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000)
        _post(
            uow_factory,
            (
                line(CASH, Direction.DEBIT, 200),
                line(ALICE, Direction.DEBIT, 500),  # line 2 — on the next page
                line(ALICE, Direction.CREDIT, 600),  # line 3 — the newest here
                line(BOB, Direction.CREDIT, 100),
            ),
        )  # the entry moves Alice by +100 in one step

        first = _statement(uow_factory, limit=1)  # [CREDIT 600] only

        assert _shown(first.rows) == [("CREDIT", 600, 1_100)]
        assert first.closing_balance == 1_100  # still exact: after the whole entry
        assert first.opening_balance is None  # the entry's other line is not on this page
        assert first.next_cursor is not None

        second = _statement(uow_factory, limit=10, cursor=first.next_cursor)

        assert _shown(second.rows) == [
            ("DEBIT", 500, 1_100),  # same entry: the same balance
            ("CREDIT", 1_000, 1_000),
        ]
        assert (second.opening_balance, second.closing_balance) == (0, 1_100)

    def test_a_wholly_known_page_reports_its_opening_balance(self, uow_factory):
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000)
        _post(
            uow_factory,
            (
                line(CASH, Direction.DEBIT, 200),
                line(ALICE, Direction.DEBIT, 500),
                line(ALICE, Direction.CREDIT, 600),
                line(BOB, Direction.CREDIT, 100),
            ),
        )

        page = _statement(uow_factory, limit=3)  # the entry's both lines + the deposit

        # The oldest entry (the deposit, +1,000) is wholly on the page.
        assert (page.opening_balance, page.closing_balance) == (0, 1_100)


class TestEmptyPages:
    def test_an_account_without_lines_has_an_empty_statement(self, uow_factory):
        open_world(uow_factory, {})

        page = _statement(uow_factory)

        assert page.rows == () and page.next_cursor is None
        assert page.opening_balance is None and page.closing_balance is None

    def test_a_cursor_at_the_beginning_yields_an_empty_page(self, uow_factory):
        open_world(uow_factory, {})
        _history(uow_factory)
        rows, _ = _walk(uow_factory, 10)

        page = _statement(uow_factory, cursor=encode_cursor(rows[-1].line.key))

        assert page.rows == () and page.next_cursor is None


class TestValidation:
    def test_the_limit_is_bounded(self, uow_factory):
        open_world(uow_factory, {})

        with pytest.raises(ValueError, match="between 1 and 100"):
            _statement(uow_factory, limit=0)
        with pytest.raises(ValueError, match="between 1 and 100"):
            _statement(uow_factory, limit=101)

    def test_an_unknown_account_is_refused(self, uow_factory):
        open_world(uow_factory, {})

        with pytest.raises(AccountNotProvisionedError):
            GetStatementHandler(uow_factory()).handle(AccountReference("990000000000000000"), 20)

    @pytest.mark.parametrize(
        "cursor",
        [
            "",
            "not-base64!!",
            "bm90IGpzb24",  # "not json"
            "WyIyMDI2LTAxLTAxVDAwOjAwOjAwIiwgIjAwIiwgMV0",  # a timestamp without a timezone
            "WyIyMDI2LTAxLTAxVDAwOjAwOjAwKzAwOjAwIiwgIm5vdC1hLXV1aWQiLCAxXQ",  # not a uuid
            "WyIyMDI2LTAxLTAxVDAwOjAwOjAwKzAwOjAwIiwgIjAwIiwgMF0",  # line number 0
            "WyIyMDI2LTAxLTAxVDAwOjAwOjAwKzAwOjAwIiwgIjAwIiwgMSwgOV0",  # four fields
        ],
    )
    def test_a_cursor_this_service_did_not_issue_is_refused(self, uow_factory, cursor):
        open_world(uow_factory, {})

        with pytest.raises(InvalidStatementCursorError):
            _statement(uow_factory, cursor=cursor)


class TestBalances:
    def test_each_page_opens_where_the_previous_one_closed(self, uow_factory):
        open_world(uow_factory, {})
        _history(uow_factory)

        _, pages = _walk(uow_factory, 2)

        # closing = balance after the page's newest line; opening = before its oldest
        assert [p.closing_balance for p in pages] == [0, 700, 1_000]
        assert [p.opening_balance for p in pages] == [700, 1_000, 0]
        # each page opens exactly where the previous one closed
        assert [p.opening_balance for p in pages[:-1]] == [p.closing_balance for p in pages[1:]]
        # Every page adds up: opening + the page's movements = closing.
        for page in pages:
            assert page.opening_balance + sum(_movement(r.line) for r in page.rows) == page.closing_balance

    def test_the_oldest_page_knows_what_came_after_it(self, uow_factory):
        """The balance at the top of a page counts the newer lines the page
        does not show (the journal's ``newer_net``)."""
        open_world(uow_factory, {})
        _history(uow_factory)
        rows, _ = _walk(uow_factory, 10)

        oldest = _statement(uow_factory, limit=1, cursor=encode_cursor(rows[-2].line.key))

        assert _shown(oldest.rows) == [HISTORY[-1]]
        assert (oldest.opening_balance, oldest.closing_balance) == (0, 1_000)

    def test_a_refused_posting_leaves_no_trace(self, uow_factory):
        open_world(uow_factory, {})
        _history(uow_factory)

        assert _withdraw(uow_factory, 1) is PostingVerdict.INSUFFICIENT_FUNDS  # balance is 0

        rows, _ = _walk(uow_factory, 10)
        assert _shown(rows) == HISTORY


class TestTheQueryPlan:
    def test_a_page_is_read_from_the_statement_index_without_sorting(self, engine):
        """The cost of a page grows with how far back the reader pages, not
        with how many lines the account has: the index alone provides the
        order, so PostgreSQL needs neither a sort nor a full scan."""
        account, entry, line = LedgerAccountModel, JournalEntryModel, JournalLineModel
        page = (
            select(line.entry_id, line.line_no, line.posted_at, entry.operation_id)
            .join(entry, entry.entry_id == line.entry_id)
            .join(account, account.reference == line.account_reference)
            .where(line.account_reference == str(ALICE))
            .order_by(line.posted_at.desc(), line.entry_id.desc(), line.line_no.desc())
            .limit(21)
            .compile(compile_kwargs={"literal_binds": True})
        )
        with engine.connect() as connection:
            for setting in ("enable_seqscan", "enable_sort", "enable_hashjoin", "enable_mergejoin"):
                connection.execute(text(f"SET LOCAL {setting} = off"))
            plan = connection.execute(text("EXPLAIN " + str(page))).scalars().all()

        assert any("ix_journal_lines_statement" in row for row in plan), plan
        assert not any("Sort" in row or "Seq Scan" in row for row in plan), plan
