"""Read-side use cases: an account, its balance and its statement.

The PostgreSQL-backed behaviour (ordering under ties, the query plan, the
cursor surviving real inserts) is covered by the integration suite; these
tests pin the use cases' own logic against the in-memory ports.
"""

import pytest

from app.application.ledger.post_journal import PostJournalCommand
from app.application.ledger.queries import (
    STATEMENT_MAX_LIMIT,
    AccountBalance,
    GetAccountHandler,
    GetBalanceHandler,
    GetStatementHandler,
    InvalidStatementCursorError,
    decode_cursor,
    encode_cursor,
)
from app.domain.ledger import (
    AccountNotProvisionedError,
    AccountReference,
    Direction,
    LedgerAccountStatus,
)
from tests.support.ledger import ALICE, BOB, CASH, line, operation
from tests.unit.application.fakes import InMemoryUnitOfWork, World


def _uow(world: World) -> InMemoryUnitOfWork:
    return InMemoryUnitOfWork(world.store)


def _post(world: World, *lines) -> None:
    world.handler.handle(PostJournalCommand(operation(), lines))


def _deposit(world: World, amount: int) -> None:
    _post(world, line(CASH, Direction.DEBIT, amount), line(ALICE, Direction.CREDIT, amount))


def _withdraw(world: World, amount: int) -> None:
    _post(world, line(ALICE, Direction.DEBIT, amount), line(CASH, Direction.CREDIT, amount))


def _statement(world: World, limit: int = 20, cursor: str | None = None):
    return GetStatementHandler(_uow(world)).handle(ALICE, limit, cursor=cursor)


def _shown(page) -> list[tuple[str, int, int]]:
    return [(r.line.direction.value, r.line.amount.amount, r.balance_after) for r in page.rows]


class TestGetAccount:
    def test_returns_the_account_as_stored(self, world: World):
        account = GetAccountHandler(_uow(world)).handle(ALICE)

        assert account.reference == ALICE
        assert account.balance.amount == 1_000_000
        assert account.status is LedgerAccountStatus.ACTIVE

    def test_an_unknown_account_is_refused(self, world: World):
        with pytest.raises(AccountNotProvisionedError, match="not provisioned"):
            GetAccountHandler(_uow(world)).handle(AccountReference("990000000000000000"))


class TestGetBalance:
    def test_reports_the_balance_and_whole_of_it_as_available(self, world: World):
        _deposit(world, 500)
        _withdraw(world, 200)

        balance = GetBalanceHandler(_uow(world)).handle(ALICE)

        assert balance == AccountBalance(
            account=ALICE,
            currency="IRR",
            balance=1_000_300,
            reserved=0,  # nothing is held
            available_balance=1_000_300,
            status="ACTIVE",
        )

    def test_a_refused_posting_leaves_the_balance_untouched(self, world: World):
        _withdraw(world, 50_000_000)

        assert GetBalanceHandler(_uow(world)).handle(ALICE).balance == 1_000_000

    def test_an_unknown_account_is_refused(self, world: World):
        with pytest.raises(AccountNotProvisionedError):
            GetBalanceHandler(_uow(world)).handle(AccountReference("990000000000000000"))


class TestStatementBalances:
    def test_the_first_page_closes_on_the_stored_balance(self, world: World):
        """The newest line's balance is the balance as of the read."""
        _withdraw(world, 300)

        page = _statement(world)

        # The world's funding credited Alice 1,000,000; then she withdrew 300.
        assert _shown(page) == [("DEBIT", 300, 999_700), ("CREDIT", 1_000_000, 1_000_000)]
        assert (page.opening_balance, page.closing_balance) == (0, 999_700)
        assert page.currency == "IRR"
        assert page.normal_balance == "CREDIT"

    def test_a_later_page_closes_where_the_previous_one_opened(self, world: World):
        """Walking backwards: what one page opens on is what the next closes on."""
        _deposit(world, 100)
        _withdraw(world, 200)
        first = _statement(world, limit=1)

        second = _statement(world, limit=1, cursor=first.next_cursor)
        third = _statement(world, limit=1, cursor=second.next_cursor)

        assert _shown(first) == [("DEBIT", 200, 999_900)]
        assert _shown(second) == [("CREDIT", 100, 1_000_100)]
        assert _shown(third) == [("CREDIT", 1_000_000, 1_000_000)]
        # Each page opens where the previous one opened, minus what it showed.
        assert first.opening_balance == second.closing_balance == 1_000_100
        assert second.opening_balance == third.closing_balance == 1_000_000
        assert third.opening_balance == 0 and third.next_cursor is None

    def test_the_lines_of_one_entry_share_the_balance_it_left(self, world: World):
        _post(
            world,
            line(CASH, Direction.DEBIT, 200),
            line(ALICE, Direction.DEBIT, 500),
            line(ALICE, Direction.CREDIT, 600),
            line(BOB, Direction.CREDIT, 100),
        )

        page = _statement(world, limit=2)

        assert _shown(page) == [("CREDIT", 600, 1_000_100), ("DEBIT", 500, 1_000_100)]

    def test_an_empty_page_carries_no_balances(self, world: World):
        page = GetStatementHandler(_uow(world)).handle(BOB, 20)

        assert page.rows == ()
        assert page.opening_balance is None and page.closing_balance is None
        assert page.next_cursor is None


    def test_the_opening_is_unknown_when_the_oldest_entry_is_cut_by_the_page(
        self, world: World
    ):
        _post(
            world,
            line(CASH, Direction.DEBIT, 200),
            line(ALICE, Direction.DEBIT, 500),
            line(ALICE, Direction.CREDIT, 600),
            line(BOB, Direction.CREDIT, 100),
        )

        page = _statement(world, limit=1)  # only [CREDIT 600]; [DEBIT 500] is on the next page

        assert _shown(page) == [("CREDIT", 600, 1_000_100)]
        assert page.closing_balance == 1_000_100
        assert page.opening_balance is None

        whole = _statement(world, limit=2)  # both lines of the entry

        assert (whole.opening_balance, whole.closing_balance) == (1_000_000, 1_000_100)


class TestStatementPaging:
    def test_a_full_page_ends_with_a_cursor_and_the_rest_follows(self, world: World):
        for amount in (100, 200, 300):
            _withdraw(world, amount)
        first = _statement(world, limit=2)

        second = _statement(world, limit=2, cursor=first.next_cursor)

        assert [r.line.amount.amount for r in first.rows] == [300, 200]
        assert [r.line.amount.amount for r in second.rows] == [100, 1_000_000]
        assert second.next_cursor is None

    def test_the_page_is_never_larger_than_asked_even_though_more_exist(self, world: World):
        _withdraw(world, 100)

        page = _statement(world, limit=1)

        assert len(page.rows) == 1 and page.next_cursor is not None

    def test_every_line_exactly_once_whatever_the_page_size(self, world: World):
        for amount in (100, 200, 300, 400):
            _withdraw(world, amount)
        everything = [r.line.key for r in _statement(world, limit=20).rows]
        assert len(everything) == 5

        for limit in (1, 2, 3, 4, 5, 20):
            keys, cursor = [], None
            for _ in range(50):  # five lines exist: far more pages than this is a stuck cursor
                page = _statement(world, limit, cursor)
                keys.extend(r.line.key for r in page.rows)
                if page.next_cursor is None:
                    break
                cursor = page.next_cursor
            else:
                raise AssertionError(f"page size {limit}: the statement never ended")
            assert keys == everything, f"page size {limit}"

    def test_a_line_that_lands_after_the_first_page_does_not_disturb_the_walk(
        self, world: World
    ):
        for amount in (100, 200, 300):
            _withdraw(world, amount)
        first = _statement(world, limit=2)

        _deposit(world, 9_999_999)  # a later posting, newer than everything on the walk

        second = _statement(world, limit=2, cursor=first.next_cursor)

        assert [r.line.amount.amount for r in second.rows] == [100, 1_000_000]
        # The first page still describes the moment it was read.
        assert first.closing_balance == 999_400


class TestStatementValidation:
    def test_the_limit_is_bounded(self, world: World):
        with pytest.raises(ValueError, match="between 1 and 100"):
            _statement(world, limit=0)
        with pytest.raises(ValueError, match="between 1 and 100"):
            _statement(world, limit=STATEMENT_MAX_LIMIT + 1)
        assert len(_statement(world, limit=STATEMENT_MAX_LIMIT).rows) == 1  # the limit itself is fine

    def test_an_unknown_account_is_refused(self, world: World):
        with pytest.raises(AccountNotProvisionedError):
            GetStatementHandler(_uow(world)).handle(AccountReference("990000000000000000"))

    @pytest.mark.parametrize(
        "cursor",
        [
            "",
            "not-base64!!",
            "bm90IGpzb24",
            "WyIyMDI2LTAxLTAxVDAwOjAwOjAwIiwgIjAwIiwgMV0",
            "WyIyMDI2LTAxLTAxVDAwOjAwOjAwKzAwOjAwIiwgIm5vdC1hLXV1aWQiLCAxXQ",
            "WyIyMDI2LTAxLTAxVDAwOjAwOjAwKzAwOjAwIiwgIjAwIiwgMF0",
        ],
    )
    def test_a_cursor_this_service_did_not_issue_is_refused(self, world: World, cursor):
        with pytest.raises(InvalidStatementCursorError):
            _statement(world, cursor=cursor)

    def test_the_same_key_round_trips_through_the_cursor_exactly(self):
        from datetime import UTC, datetime
        from uuid import uuid4

        key = (datetime(2026, 11, 23, 10, 20, 30, 123456, tzinfo=UTC), uuid4(), 7)

        assert decode_cursor(encode_cursor(key)) == key
