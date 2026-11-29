"""ReplayDeadLettersHandler — the recovery of what the consumer gave up on (in-memory ports).

The PostgreSQL-backed store is covered by the integration suite; these
tests pin the use case's own logic: a dead letter is handed back to its
handler whole, one that is taken stops waiting, one that fails again goes
on waiting with why — and a message whose effect landed the first time
changes nothing twice.

The dead letter most of these replay is an ``account.opened`` in a version
the ledger did not speak when it arrived: the situation a producer upgraded
before its consumers creates.
"""

import json
from uuid import uuid4

from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.events.ports import Failure
from app.application.ledger.events.replay_dead_letters import (
    ReplayDeadLettersHandler,
    ReplayReport,
)
from app.domain.ledger import AccountReference
from tests.support.events import (
    ALICES_NUMBER,
    CAROLS_NUMBER,
    account_opened,
    at,
    given_up_on,
    on_the_wire,
)
from tests.support.versions import ALedgerThatSpeaksVersion2, opening_v2
from tests.unit.application.fakes import InMemoryDeadLetterStore, InMemoryStore, InMemoryUnitOfWork

WHY = (
    "UnsupportedEventVersionError: account.opened with schema_version 2 is not a version"
    " the ledger speaks (it speaks 1)"
)
GAVE_UP = dict(failure=Failure.UNPROCESSABLE, reason="why it was given up on")


def _handlers(*handler_types) -> tuple[InMemoryStore, tuple[AccountLifecycleHandler, ...]]:
    """One in-memory ledger, and a handler of each given kind over it."""
    store = InMemoryStore()
    return store, tuple(kind(lambda: InMemoryUnitOfWork(store)) for kind in handler_types)


def _from_a_newer_account_service() -> dict:
    return opening_v2(uuid4(), ALICES_NUMBER, occurred_at=at(0))


def _replay(dead_letters, handler, *, batch_limit: int = 100) -> ReplayDeadLettersHandler:
    return ReplayDeadLettersHandler(dead_letters, handler.handle, batch_limit=batch_limit)


def test_an_event_a_newer_producer_sent_is_applied_once_the_ledger_speaks_its_version() -> None:
    store, (_, after) = _handlers(AccountLifecycleHandler, ALedgerThatSpeaksVersion2)
    dead_letters = InMemoryDeadLetterStore()
    dead_letters.record(given_up_on(_from_a_newer_account_service(), **GAVE_UP))
    assert list(store.accounts) == []  # it could not be applied as it arrived

    report = _replay(dead_letters, after).replay()  # after the upgrade

    assert report == ReplayReport(replayed=1, still_waiting=0)
    assert list(store.accounts) == [AccountReference(ALICES_NUMBER)]
    (kept,) = dead_letters.kept.values()
    assert (kept.replayed_at is not None, kept.replay_attempts, kept.last_error) == (True, 1, None)
    assert dead_letters.pending(10) == ()  # nothing waits any more


def test_one_that_fails_again_goes_on_waiting_with_why() -> None:
    store, (still_the_old_ledger,) = _handlers(AccountLifecycleHandler)
    dead_letters = InMemoryDeadLetterStore()
    dead_letters.record(given_up_on(_from_a_newer_account_service(), **GAVE_UP))

    report = _replay(dead_letters, still_the_old_ledger).replay()

    assert report == ReplayReport(replayed=0, still_waiting=1)
    assert store.accounts == {}
    (kept,) = dead_letters.kept.values()
    assert (kept.replay_attempts, kept.last_error, kept.replayed_at) == (1, WHY, None)
    (waiting,) = dead_letters.pending(10)
    assert (waiting.failure, waiting.reason) == (
        Failure.UNPROCESSABLE,
        "why it was given up on",
    )  # why it was given up on is not overwritten by why the replay failed


def test_the_rest_are_replayed_after_one_fails() -> None:
    store, (handler,) = _handlers(AccountLifecycleHandler)
    dead_letters = InMemoryDeadLetterStore()
    dead_letters.record(given_up_on(_from_a_newer_account_service(), **GAVE_UP))
    carols = account_opened(uuid4(), CAROLS_NUMBER, occurred_at=at(0))
    dead_letters.record(
        given_up_on(
            carols,
            failure=Failure.RETRIES_EXHAUSTED,
            reason="OperationalError: the database was down",
            attempts=6,
            offset=1,
        )
    )

    report = _replay(dead_letters, handler).replay()

    assert report == ReplayReport(replayed=1, still_waiting=1)
    assert list(store.accounts) == [AccountReference(CAROLS_NUMBER)]
    assert sorted(kept.replay_attempts for kept in dead_letters.kept.values()) == [1, 1]


def test_a_message_whose_effect_landed_already_changes_nothing_twice() -> None:
    """The handler committed, and what failed came after: the inbox knows the event."""
    store, (handler,) = _handlers(AccountLifecycleHandler)
    message = account_opened(uuid4(), ALICES_NUMBER, occurred_at=at(0))
    handler.handle(json.loads(on_the_wire(message)))
    dead_letters = InMemoryDeadLetterStore()
    dead_letters.record(
        given_up_on(message, failure=Failure.RETRIES_EXHAUSTED, reason="failed after it applied")
    )

    report = _replay(dead_letters, handler).replay()

    assert report == ReplayReport(replayed=1, still_waiting=0)
    assert (len(store.accounts), len(store.processed), len(store.outbox)) == (1, 1, 1)


def test_a_message_that_is_not_even_json_fails_again_and_stays() -> None:
    store, (handler,) = _handlers(AccountLifecycleHandler)
    dead_letters = InMemoryDeadLetterStore()
    dead_letters.record(
        given_up_on("not json at all", failure=Failure.UNPROCESSABLE, reason="not JSON")
    )

    report = _replay(dead_letters, handler).replay()

    assert report == ReplayReport(replayed=0, still_waiting=1)
    (kept,) = dead_letters.kept.values()
    assert kept.last_error.startswith("JSONDecodeError:")


def test_only_a_batch_is_replayed_at_a_time() -> None:
    store, (handler,) = _handlers(AccountLifecycleHandler)
    dead_letters = InMemoryDeadLetterStore()
    for number in range(3):
        opened = account_opened(uuid4(), f"90301970010112346{number}", occurred_at=at(0))
        dead_letters.record(
            given_up_on(opened, failure=Failure.RETRIES_EXHAUSTED, reason="down", offset=number)
        )
    replay = _replay(dead_letters, handler, batch_limit=2)

    assert [replay.replay() for _ in range(3)] == [
        ReplayReport(replayed=2, still_waiting=0),
        ReplayReport(replayed=1, still_waiting=0),
        ReplayReport(replayed=0, still_waiting=0),
    ]
    assert len(store.accounts) == 3


def test_nothing_waiting_is_a_quiet_replay() -> None:
    _, (handler,) = _handlers(AccountLifecycleHandler)

    assert _replay(InMemoryDeadLetterStore(), handler).replay() == ReplayReport(
        replayed=0, still_waiting=0
    )
