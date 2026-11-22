"""PostJournalHandler — idempotency, atomicity and the final-outcome rule."""

from dataclasses import dataclass
from uuid import uuid4

import pytest

from app.application.ledger.post_journal import (
    PostingVerdict,
    PostJournalCommand,
    PostJournalHandler,
)
from app.domain.ledger import (
    AccountReference,
    Currency,
    Direction,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    Money,
    OperationId,
    OperationRequestMismatchError,
    PostingOperation,
    RequestFingerprint,
    UnbalancedJournalError,
    apply_entry,
    default_chart,
)
from tests.unit.application.fakes import InMemoryStore, InMemoryUnitOfWork

ALICE = AccountReference("901019700101123456")
BOB = AccountReference("902019850522678907")
FEE = AccountReference.fee_income()
RAIL = AccountReference.external_settlement()


def _irr(amount: int) -> Money:
    return Money(amount, Currency.IRR)


def _line(account: AccountReference, direction: Direction, amount: int) -> JournalLine:
    return JournalLine(account, direction, _irr(amount))


def _operation() -> OperationId:
    return OperationId(f"{uuid4()}:execute")


def _transfer(*, amount: int = 100, fee: int = 25) -> tuple[JournalLine, ...]:
    """Alice sends ``amount`` to Bob in-bank and pays ``fee`` for it."""
    return (
        _line(ALICE, Direction.DEBIT, amount + fee),
        _line(BOB, Direction.CREDIT, amount),
        _line(FEE, Direction.CREDIT, fee),
    )


@dataclass
class World:
    store: InMemoryStore
    handler: PostJournalHandler


@pytest.fixture
def world() -> World:
    chart = default_chart()
    store = InMemoryStore()
    for reference, balance in ((ALICE, 1_000_000), (BOB, 0), (FEE, 0), (RAIL, 0)):
        store.accounts[reference] = LedgerAccount.provision(reference, chart, _irr(balance))
    return World(store=store, handler=PostJournalHandler(InMemoryUnitOfWork(store)))


def _balance(world: World, reference: AccountReference) -> Money:
    return world.store.accounts[reference].balance


def test_posts_a_transfer_and_moves_every_account(world: World) -> None:
    result = world.handler.handle(PostJournalCommand(_operation(), _transfer(amount=100)))

    assert result.verdict is PostingVerdict.POSTED
    assert result.replayed is False
    assert _balance(world, ALICE) == _irr(999_875)
    assert _balance(world, BOB) == _irr(100)
    assert _balance(world, FEE) == _irr(25)
    assert list(world.store.entries) == [result.journal_entry_id]
    assert world.store.operations[result.operation_id].is_posted


def test_replaying_the_same_request_never_posts_twice(world: World) -> None:
    command = PostJournalCommand(_operation(), _transfer(amount=100))
    first = world.handler.handle(command)
    second = world.handler.handle(command)

    assert second.verdict is PostingVerdict.DUPLICATE
    assert second.replayed is True
    assert second.journal_entry_id == first.journal_entry_id
    assert _balance(world, ALICE) == _irr(999_875)
    assert len(world.store.entries) == 1


def test_line_order_does_not_change_the_request(world: World) -> None:
    lines = _transfer(amount=100)
    command = PostJournalCommand(_operation(), lines)
    world.handler.handle(command)

    replay = world.handler.handle(PostJournalCommand(command.operation_id, tuple(reversed(lines))))

    assert replay.verdict is PostingVerdict.DUPLICATE
    assert _balance(world, ALICE) == _irr(999_875)


def test_same_operation_id_with_a_different_request_is_a_conflict(world: World) -> None:
    operation = _operation()
    world.handler.handle(PostJournalCommand(operation, _transfer(amount=100)))

    with pytest.raises(OperationRequestMismatchError, match="different request"):
        world.handler.handle(PostJournalCommand(operation, _transfer(amount=200)))

    assert _balance(world, ALICE) == _irr(999_875)  # nothing else moved


def test_insufficient_funds_is_recorded_and_moves_nothing(world: World) -> None:
    result = world.handler.handle(PostJournalCommand(_operation(), _transfer(amount=10_000_000)))

    assert result.verdict is PostingVerdict.INSUFFICIENT_FUNDS
    assert result.replayed is False
    assert result.journal_entry_id is None
    assert result.detail  # the account-level reason is kept
    assert _balance(world, ALICE) == _irr(1_000_000)
    assert _balance(world, BOB) == _irr(0)
    assert world.store.entries == {}
    assert not world.store.operations[result.operation_id].is_posted


def test_a_rejected_operation_stays_rejected(world: World) -> None:
    command = PostJournalCommand(_operation(), _transfer(amount=10_000_000))
    world.handler.handle(command)

    # Alice tops up; the SAME operation id still never posts.
    world.store.accounts[ALICE] = world.store.accounts[ALICE].apply_lines(
        (_line(ALICE, Direction.CREDIT, 20_000_000),)
    )
    replay = world.handler.handle(command)

    assert replay.verdict is PostingVerdict.INSUFFICIENT_FUNDS
    assert replay.replayed is True
    assert world.store.entries == {}


def test_an_unknown_destination_is_account_ineligible(world: World) -> None:
    lines = (
        _line(ALICE, Direction.DEBIT, 100),
        _line(AccountReference("990000000000000000"), Direction.CREDIT, 100),
    )

    result = world.handler.handle(PostJournalCommand(_operation(), lines))

    assert result.verdict is PostingVerdict.ACCOUNT_INELIGIBLE
    assert _balance(world, ALICE) == _irr(1_000_000)


def test_a_suspended_account_refuses_the_whole_posting(world: World) -> None:
    world.store.accounts[BOB] = world.store.accounts[BOB].suspend()

    result = world.handler.handle(PostJournalCommand(_operation(), _transfer(amount=100)))

    assert result.verdict is PostingVerdict.ACCOUNT_INELIGIBLE
    assert _balance(world, ALICE) == _irr(1_000_000)  # no partial posting
    assert _balance(world, FEE) == _irr(0)
    assert world.store.entries == {}


def test_a_malformed_request_is_not_recorded(world: World) -> None:
    unbalanced = (_line(ALICE, Direction.DEBIT, 100), _line(BOB, Direction.CREDIT, 90))

    with pytest.raises(UnbalancedJournalError):
        world.handler.handle(PostJournalCommand(_operation(), unbalanced))

    assert world.store.operations == {}
    assert _balance(world, ALICE) == _irr(1_000_000)


def test_an_external_posting_parks_the_funds_in_transit(world: World) -> None:
    # Alice sends 2,000 out through a rail and pays a 25 fee: her deposit
    # goes down and the in-transit settlement (owed to the rail) goes up
    # — recorded as a CREDIT, like every other obligation.
    lines = (
        _line(ALICE, Direction.DEBIT, 2_025),
        _line(RAIL, Direction.CREDIT, 2_000),
        _line(FEE, Direction.CREDIT, 25),
    )

    result = world.handler.handle(PostJournalCommand(_operation(), lines))

    assert result.verdict is PostingVerdict.POSTED
    assert _balance(world, ALICE) == _irr(997_975)
    assert _balance(world, RAIL) == _irr(2_000)
    assert _balance(world, FEE) == _irr(25)


def test_the_unique_race_loser_replays_the_winners_outcome(world: World) -> None:
    command = PostJournalCommand(_operation(), _transfer(amount=100))
    winner_entry = JournalEntry.post(command.operation_id, command.lines, entry_id=uuid4())

    def concurrent_winner() -> None:
        for account in apply_entry(winner_entry, world.store.accounts.values()).accounts:
            world.store.accounts[account.reference] = account
        world.store.entries[winner_entry.entry_id] = winner_entry
        world.store.operations[command.operation_id] = PostingOperation.posted(
            command.operation_id, RequestFingerprint.of(command.lines), winner_entry.entry_id
        )

    world.store.before_commit = concurrent_winner
    result = world.handler.handle(command)

    assert result.verdict is PostingVerdict.DUPLICATE
    assert result.journal_entry_id == winner_entry.entry_id
    assert _balance(world, ALICE) == _irr(999_875)  # posted exactly once
    assert len(world.store.entries) == 1
