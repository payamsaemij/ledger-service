"""The balance projection against real PostgreSQL.

``ledger_accounts.balance`` is a projection: it must always equal what the
account's journal lines add up to, and it must be rebuildable from them
when it does not. The reference for "what the lines add up to" is the
domain's own rule (``net_movement``) applied to the lines read back from
the database; the repository's SQL aggregate and the rebuild use case are
both checked against it.
"""

from collections import defaultdict

import pytest
from sqlalchemy import text

from app.application.ledger.balances import BalanceDiscrepancy, RebuildBalancesHandler
from app.application.ledger.post_journal import PostJournalCommand, PostJournalHandler
from app.domain.ledger import (
    AccountReference,
    Direction,
    FloorBreachError,
    JournalLine,
    net_movement,
)
from tests.support.database import balance, count
from tests.support.ledger import (
    ALICE,
    BOB,
    CASH,
    FEE,
    INTEREST,
    LOANS,
    RAIL,
    irr,
    line,
    operation,
    transfer_lines,
)
from tests.support.world import open_world

RICH_WORLD = {ALICE: 1_000_000, BOB: 0, FEE: 0}


def _exercise(uow_factory) -> None:
    """One posting of each kind: in-bank, external, a deposit and a withdrawal."""
    handler = PostJournalHandler(uow_factory())
    handler.handle(PostJournalCommand(operation(), transfer_lines()))
    handler.handle(
        PostJournalCommand(
            operation(),
            (
                line(ALICE, Direction.DEBIT, 2_025),
                line(RAIL, Direction.CREDIT, 2_000),
                line(FEE, Direction.CREDIT, 25),
            ),
        )
    )
    handler.handle(
        PostJournalCommand(
            operation(),
            (line(CASH, Direction.DEBIT, 5_000), line(ALICE, Direction.CREDIT, 5_000)),
        )
    )
    handler.handle(
        PostJournalCommand(
            operation(),
            (line(BOB, Direction.DEBIT, 100), line(CASH, Direction.CREDIT, 100)),
        )
    )


def _two_readings(uow_factory, engine) -> tuple[dict[AccountReference, int], dict[AccountReference, int]]:
    """The journal total per account, by the repository's SQL aggregate and by
    the domain's rule over the stored lines."""
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT account_reference, direction, amount FROM journal_lines")
        ).all()
    lines_of: dict[str, list[JournalLine]] = defaultdict(list)
    for reference, direction, amount in rows:
        lines_of[reference].append(
            JournalLine(AccountReference(reference), Direction(direction), irr(amount))
        )

    with uow_factory() as uow:
        accounts = uow.accounts.get_locked(uow.accounts.journal_balances())
        by_sql = uow.accounts.journal_balances()

    by_domain = {
        reference: net_movement(account.normal_balance, lines_of.get(str(reference), ()))
        for reference, account in accounts.items()
    }
    return by_sql, by_domain


def _drift(engine, reference: AccountReference, delta: int) -> None:
    """Move a stored balance WITHOUT touching the journal — the corruption a
    projection can suffer (a bug, a manual edit)."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE ledger_accounts SET balance = balance + :delta"
                " WHERE reference = :reference"
            ),
            {"delta": delta, "reference": str(reference)},
        )


def _versions(engine) -> dict[str, int]:
    with engine.connect() as connection:
        return dict(
            connection.execute(text("SELECT reference, version FROM ledger_accounts")).all()
        )


def test_an_account_without_lines_has_a_journal_balance_of_zero(uow_factory, engine):
    """Every account of the world, the ledger's own five among them: they
    exist from the start, so the first posting that moves one finds it."""
    open_world(uow_factory, RICH_WORLD)

    by_sql, by_domain = _two_readings(uow_factory, engine)

    assert by_sql == by_domain == {
        ALICE: 1_000_000,
        BOB: 0,
        FEE: 0,
        RAIL: 0,
        CASH: 1_000_000,
        LOANS: 0,
        INTEREST: 0,
    }


def test_the_stored_balances_are_exactly_what_the_journal_adds_up_to(uow_factory, engine):
    open_world(uow_factory, RICH_WORLD)
    _exercise(uow_factory)

    by_sql, by_domain = _two_readings(uow_factory, engine)

    assert by_sql == by_domain == {
        ALICE: 1_002_850,
        BOB: 0,
        FEE: 50,
        RAIL: 2_000,
        CASH: 1_004_900,
        LOANS: 0,
        INTEREST: 0,
    }
    assert {reference: balance(engine, reference) for reference in by_domain} == by_domain


def test_a_consistent_database_has_no_discrepancies(uow_factory, engine):
    open_world(uow_factory, RICH_WORLD)
    _exercise(uow_factory)

    assert RebuildBalancesHandler(uow_factory()).discrepancies() == ()


def test_a_drifted_projection_is_reported_with_both_numbers(uow_factory, engine):
    open_world(uow_factory, RICH_WORLD)
    _exercise(uow_factory)
    _drift(engine, ALICE, 500)

    found = RebuildBalancesHandler(uow_factory()).discrepancies()

    assert found == (BalanceDiscrepancy(account=ALICE, projected=1_003_350, per_journal=1_002_850),)
    assert balance(engine, ALICE) == 1_003_350  # reporting writes nothing


def test_rebuild_repairs_exactly_the_drifted_accounts(uow_factory, engine):
    open_world(uow_factory, RICH_WORLD)
    _exercise(uow_factory)
    _drift(engine, ALICE, 500)
    _drift(engine, CASH, -900)
    lines_before = count(engine, "journal_lines")
    handler = RebuildBalancesHandler(uow_factory())

    corrected = handler.rebuild()

    assert set(corrected) == {
        BalanceDiscrepancy(account=ALICE, projected=1_003_350, per_journal=1_002_850),
        BalanceDiscrepancy(account=CASH, projected=1_004_000, per_journal=1_004_900),
    }
    assert len(corrected) == 2
    assert balance(engine, ALICE) == 1_002_850
    assert balance(engine, CASH) == 1_004_900
    assert balance(engine, BOB) == 0  # already agreed: neither rewritten nor reported
    assert handler.discrepancies() == ()
    assert count(engine, "journal_lines") == lines_before  # the journal was never touched


def test_rebuild_on_a_consistent_database_changes_nothing(uow_factory, engine):
    open_world(uow_factory, RICH_WORLD)
    _exercise(uow_factory)
    before = _versions(engine)

    assert RebuildBalancesHandler(uow_factory()).rebuild() == ()
    assert _versions(engine) == before


def test_rebuild_refuses_a_journal_total_below_the_floor(uow_factory, engine):
    open_world(uow_factory, RICH_WORLD)
    _exercise(uow_factory)
    # The account now claims a floor its journal lines cannot support:
    # they add up to 1,002,850, less than the 1,003,000 demanded.
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE ledger_accounts SET balance = 1003350, min_balance = 1003000"
                " WHERE reference = :reference"
            ),
            {"reference": str(ALICE)},
        )

    with pytest.raises(FloorBreachError):
        RebuildBalancesHandler(uow_factory()).rebuild()

    assert balance(engine, ALICE) == 1_003_350  # refused means nothing was written
