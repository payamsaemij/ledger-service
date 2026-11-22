"""RebuildBalancesHandler — the projection is checked against, and repaired from, the journal."""

from dataclasses import replace

import pytest

from app.application.ledger.balances import BalanceDiscrepancy, RebuildBalancesHandler
from app.application.ledger.post_journal import PostJournalCommand
from app.domain.ledger import AccountReference, Direction, FloorBreachError
from tests.support.ledger import ALICE, BOB, CASH, FEE, RAIL, irr, line, operation, transfer_lines
from tests.unit.application.fakes import InMemoryUnitOfWork, World


def _tamper(world: World, reference: AccountReference, projected: int) -> None:
    """Write a balance the journal never produced — the corruption a rebuild exists for."""
    world.store.accounts[reference] = world.store.accounts[reference].reproject(
        irr(projected)
    )


def test_a_funded_world_has_no_discrepancies(world: World) -> None:
    assert RebuildBalancesHandler(InMemoryUnitOfWork(world.store)).discrepancies() == ()


def test_postings_keep_the_projection_equal_to_the_journal(world: World) -> None:
    world.handler.handle(PostJournalCommand(operation(), transfer_lines()))
    world.handler.handle(
        PostJournalCommand(
            operation(),
            (
                line(ALICE, Direction.DEBIT, 2_025),
                line(RAIL, Direction.CREDIT, 2_000),
                line(FEE, Direction.CREDIT, 25),
            ),
        )
    )

    assert RebuildBalancesHandler(InMemoryUnitOfWork(world.store)).discrepancies() == ()


def test_a_tampered_projection_is_reported_with_both_numbers(world: World) -> None:
    _tamper(world, ALICE, 500)

    found = RebuildBalancesHandler(InMemoryUnitOfWork(world.store)).discrepancies()

    assert found == (BalanceDiscrepancy(account=ALICE, projected=500, per_journal=1_000_000),)
    assert world.store.accounts[ALICE].balance == irr(500)  # reporting changes nothing


def test_rebuild_repairs_exactly_the_disagreeing_accounts(world: World) -> None:
    world.handler.handle(PostJournalCommand(operation(), transfer_lines()))
    _tamper(world, ALICE, 500)
    _tamper(world, CASH, 7)
    handler = RebuildBalancesHandler(InMemoryUnitOfWork(world.store))

    corrected = handler.rebuild()

    # Order follows the lock order, which the fake does not define: compare as sets.
    assert set(corrected) == {
        BalanceDiscrepancy(account=ALICE, projected=500, per_journal=999_875),
        BalanceDiscrepancy(account=CASH, projected=7, per_journal=1_000_000),
    }
    assert len(corrected) == 2
    assert world.store.accounts[ALICE].balance == irr(999_875)
    assert world.store.accounts[CASH].balance == irr(1_000_000)
    assert world.store.accounts[BOB].balance == irr(100)  # untouched, it already agreed
    assert handler.discrepancies() == ()


def test_rebuild_on_a_consistent_world_changes_nothing(world: World) -> None:
    before = dict(world.store.accounts)

    assert RebuildBalancesHandler(InMemoryUnitOfWork(world.store)).rebuild() == ()
    assert world.store.accounts == before


def test_rebuild_refuses_a_journal_that_adds_up_below_the_floor(world: World) -> None:
    # The account claims a balance above its floor, but its journal lines
    # only support less than the floor: a rebuild must refuse, not write it.
    alice = world.store.accounts[ALICE]
    world.store.accounts[ALICE] = replace(
        alice, balance=irr(1_500_000), min_balance=irr(1_200_000)
    )
    handler = RebuildBalancesHandler(InMemoryUnitOfWork(world.store))

    with pytest.raises(FloorBreachError):
        handler.rebuild()

    assert world.store.accounts[ALICE].balance == irr(1_500_000)  # nothing was written
