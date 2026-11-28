"""PostJournalHandler — idempotency, atomicity and the final-outcome rule."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.ledger.post_journal import PostingVerdict, PostJournalCommand
from app.domain.ledger import (
    AccountReference,
    Direction,
    JournalEntry,
    Money,
    OperationRequestMismatchError,
    PostingOperation,
    RequestFingerprint,
    UnbalancedJournalError,
    apply_entry,
)
from tests.support.ledger import (
    ALICE,
    BOB,
    CASH,
    FEE,
    RAIL,
    blocked,
    irr,
    line,
    operation,
    transfer_lines,
)
from tests.unit.application.fakes import World


def _balance(world: World, reference: AccountReference) -> Money:
    return world.store.accounts[reference].balance


def test_posts_a_transfer_and_moves_every_account(world: World) -> None:
    result = world.handler.handle(PostJournalCommand(operation(), transfer_lines()))

    assert result.verdict is PostingVerdict.POSTED
    assert result.replayed is False
    assert _balance(world, ALICE) == irr(999_875)
    assert _balance(world, BOB) == irr(100)
    assert _balance(world, FEE) == irr(25)
    assert world.posted() == 1
    assert world.store.operations[result.operation_id].is_posted


def test_replaying_the_same_request_never_posts_twice(world: World) -> None:
    command = PostJournalCommand(operation(), transfer_lines())
    first = world.handler.handle(command)
    second = world.handler.handle(command)

    assert second.verdict is PostingVerdict.DUPLICATE
    assert second.replayed is True
    assert second.journal_entry_id == first.journal_entry_id
    assert _balance(world, ALICE) == irr(999_875)
    assert world.posted() == 1


def test_line_order_does_not_change_the_request(world: World) -> None:
    lines = transfer_lines()
    command = PostJournalCommand(operation(), lines)
    world.handler.handle(command)

    replay = world.handler.handle(
        PostJournalCommand(command.operation_id, tuple(reversed(lines)))
    )

    assert replay.verdict is PostingVerdict.DUPLICATE
    assert _balance(world, ALICE) == irr(999_875)


def test_same_operation_id_with_a_different_request_is_a_conflict(world: World) -> None:
    operation_id = operation()
    world.handler.handle(PostJournalCommand(operation_id, transfer_lines()))

    with pytest.raises(OperationRequestMismatchError, match="different request"):
        world.handler.handle(
            PostJournalCommand(operation_id, transfer_lines(amount=200))
        )

    assert _balance(world, ALICE) == irr(999_875)  # nothing else moved


def test_insufficient_funds_is_recorded_and_moves_nothing(world: World) -> None:
    result = world.handler.handle(
        PostJournalCommand(operation(), transfer_lines(amount=10_000_000))
    )

    assert result.verdict is PostingVerdict.INSUFFICIENT_FUNDS
    assert result.replayed is False
    assert result.journal_entry_id is None
    assert result.detail  # the account-level reason is kept
    assert _balance(world, ALICE) == irr(1_000_000)
    assert _balance(world, BOB) == irr(0)
    assert world.posted() == 0
    assert not world.store.operations[result.operation_id].is_posted


def test_a_rejected_operation_stays_rejected(world: World) -> None:
    command = PostJournalCommand(operation(), transfer_lines(amount=10_000_000))
    world.handler.handle(command)

    # Alice deposits more; the SAME operation id still never posts.
    world.handler.handle(
        PostJournalCommand(
            operation(),
            (
                line(CASH, Direction.DEBIT, 20_000_000),
                line(ALICE, Direction.CREDIT, 20_000_000),
            ),
        )
    )
    replay = world.handler.handle(command)

    assert replay.verdict is PostingVerdict.INSUFFICIENT_FUNDS
    assert replay.replayed is True
    assert world.posted() == 1  # the deposit only


def test_an_unknown_destination_is_account_ineligible(world: World) -> None:
    lines = (
        line(ALICE, Direction.DEBIT, 100),
        line(AccountReference("990000000000000000"), Direction.CREDIT, 100),
    )

    result = world.handler.handle(PostJournalCommand(operation(), lines))

    assert result.verdict is PostingVerdict.ACCOUNT_INELIGIBLE
    assert _balance(world, ALICE) == irr(1_000_000)


def test_a_blocked_account_refuses_the_whole_posting(world: World) -> None:
    world.store.accounts[BOB] = blocked(world.store.accounts[BOB])

    result = world.handler.handle(PostJournalCommand(operation(), transfer_lines()))

    assert result.verdict is PostingVerdict.ACCOUNT_INELIGIBLE
    assert _balance(world, ALICE) == irr(1_000_000)  # no partial posting
    assert _balance(world, FEE) == irr(0)
    assert world.posted() == 0


def test_a_malformed_request_is_not_recorded(world: World) -> None:
    operation_id = operation()
    unbalanced = (line(ALICE, Direction.DEBIT, 100), line(BOB, Direction.CREDIT, 90))

    with pytest.raises(UnbalancedJournalError):
        world.handler.handle(PostJournalCommand(operation_id, unbalanced))

    assert operation_id not in world.store.operations
    assert _balance(world, ALICE) == irr(1_000_000)


def test_an_external_posting_parks_the_funds_in_transit(world: World) -> None:
    # Alice sends 2,000 out through a rail and pays a 25 fee: her deposit
    # goes down and the in-transit settlement (owed to the rail) goes up
    # — recorded as a CREDIT, like every other obligation.
    lines = (
        line(ALICE, Direction.DEBIT, 2_025),
        line(RAIL, Direction.CREDIT, 2_000),
        line(FEE, Direction.CREDIT, 25),
    )

    result = world.handler.handle(PostJournalCommand(operation(), lines))

    assert result.verdict is PostingVerdict.POSTED
    assert _balance(world, ALICE) == irr(997_975)
    assert _balance(world, RAIL) == irr(2_000)
    assert _balance(world, FEE) == irr(25)


def test_the_unique_race_loser_replays_the_winners_outcome(world: World) -> None:
    command = PostJournalCommand(operation(), transfer_lines())
    winner_entry = JournalEntry.post(command.operation_id, command.lines, entry_id=uuid4())

    def concurrent_winner() -> None:
        for account in apply_entry(winner_entry, world.store.accounts.values()).accounts:
            world.store.accounts[account.reference] = account
        world.store.entries[winner_entry.entry_id] = winner_entry
        world.store.operations[command.operation_id] = PostingOperation.posted(
            command.operation_id,
            RequestFingerprint.of(command.lines),
            winner_entry.entry_id,
        )

    world.store.before_commit = concurrent_winner
    result = world.handler.handle(command)

    assert result.verdict is PostingVerdict.DUPLICATE
    assert result.journal_entry_id == winner_entry.entry_id
    assert _balance(world, ALICE) == irr(999_875)  # posted exactly once
    assert world.posted() == 1


def test_the_entry_is_stamped_once_the_account_locks_are_held(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``posted_at`` orders a statement, so it must follow the order in which
    postings were APPLIED (under the account locks), not the order in which
    the requests started (before the locks).

    The use case stamps the entry after ``get_locked`` returns; the test
    replaces the use case's clock with one that is only readable once the
    locks are held.
    """
    import datetime as clock

    from app.application.ledger.commands import post_journal

    applied_at = clock.datetime(2026, 1, 1, 12, 0, 5, tzinfo=clock.UTC)
    locks_held = False

    def now(tz):
        assert locks_held, "the entry was stamped before the account locks were held"
        return applied_at

    monkeypatch.setattr(post_journal, "datetime", SimpleNamespace(now=now))
    accounts_of = world.handler._uow.accounts
    original = accounts_of.get_locked

    def get_locked_and_note(references):
        nonlocal locks_held
        locked = original(references)
        locks_held = True
        return locked

    accounts_of.get_locked = get_locked_and_note

    result = world.handler.handle(PostJournalCommand(operation(), transfer_lines()))

    assert world.store.entries[result.journal_entry_id].posted_at == applied_at
    assert locks_held
