"""Real parallelism against PostgreSQL.

The row locks (``get_locked``), the deterministic lock order and the
operation-id uniqueness are the whole concurrency story of a posting.
These tests run genuine threads with genuine transactions to show what
each one buys: no lost update, no breach of the floor, no deadlock, and
one posting per operation id.
"""

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

from app.application.ledger.balances import RebuildBalancesHandler
from app.application.ledger.post_journal import (
    PostingVerdict,
    PostJournalCommand,
    PostJournalHandler,
)
from app.domain.ledger import AccountReference, Direction
from tests.support.database import balance, count
from tests.support.ledger import ALICE, BOB, FEE, line, operation, transfer_lines
from tests.support.world import open_world

THREADS = 10


def _in_parallel(jobs: list[Callable[[], object]]) -> list[object]:
    """Run the jobs on one thread each, released together by a barrier.

    Each result is the job's return value, or the exception it raised — so a
    test that expected a verdict fails with that exception on screen instead
    of hiding it in a worker thread.
    """
    gate = Barrier(len(jobs))

    def run(job: Callable[[], object]) -> object:
        gate.wait(timeout=15)  # every thread reaches its unit of work at once
        try:
            return job()
        except Exception as error:  # noqa: BLE001 — handed to the test, never hidden
            return error

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(run, jobs))


def _send(
    uow_factory, sender: AccountReference, receiver: AccountReference, amount: int
) -> Callable[[], PostingVerdict]:
    """One in-bank posting of ``amount`` from ``sender`` to ``receiver``, on
    its own thread, its own unit of work and its own operation id."""

    def job() -> PostingVerdict:
        command = PostJournalCommand(
            operation(),
            (
                line(sender, Direction.DEBIT, amount),
                line(receiver, Direction.CREDIT, amount),
            ),
        )
        return PostJournalHandler(uow_factory()).handle(command).verdict

    return job


class TestLostUpdates:
    def test_parallel_postings_never_lose_an_update(self, uow_factory, engine):
        world = open_world(uow_factory)

        verdicts = _in_parallel([_send(uow_factory, ALICE, BOB, 100) for _ in range(THREADS)])

        assert verdicts == [PostingVerdict.POSTED] * THREADS
        assert balance(engine, ALICE) == 0  # 1,000 minus ten times 100, all ten counted
        assert balance(engine, BOB) == 1_000
        assert count(engine, "journal_entries") == world.entries + THREADS
        assert RebuildBalancesHandler(uow_factory()).discrepancies() == ()

    def test_parallel_postings_never_breach_the_floor(self, uow_factory, engine):
        world = open_world(uow_factory, {ALICE: 500, BOB: 0, FEE: 0})

        verdicts = _in_parallel([_send(uow_factory, ALICE, BOB, 100) for _ in range(THREADS)])

        # Exactly as many fit as the balance allows; the rest are refused, not queued.
        assert verdicts.count(PostingVerdict.POSTED) == 5
        assert verdicts.count(PostingVerdict.INSUFFICIENT_FUNDS) == 5
        assert balance(engine, ALICE) == 0
        assert balance(engine, BOB) == 500
        assert count(engine, "journal_entries") == world.entries + 5
        # Every attempt was answered for good: nothing to retry, nothing half-done.
        assert count(engine, "posting_operations") == world.entries + THREADS


class TestDeadlocks:
    def test_postings_in_opposite_directions_do_not_deadlock(self, uow_factory, engine):
        """The everyday case: every posting locks ALL its accounts in one
        ``get_locked`` call, so opposing transfers queue behind each other."""
        open_world(uow_factory, {ALICE: 1_000, BOB: 1_000, FEE: 0})
        jobs = []
        for number in range(THREADS):
            # Half the threads move money Alice -> Bob, the other half Bob -> Alice.
            sender, receiver = (ALICE, BOB) if number % 2 == 0 else (BOB, ALICE)
            jobs.append(_send(uow_factory, sender, receiver, 100))

        verdicts = _in_parallel(jobs)

        assert verdicts == [PostingVerdict.POSTED] * THREADS
        assert balance(engine, ALICE) == 1_000  # five out, five in
        assert balance(engine, BOB) == 1_000

    def test_locks_taken_in_two_steps_in_opposite_orders_deadlock(self, uow_factory, engine):
        """The hazard the one-call rule exists for.

        Two transactions each lock one account and then each asks for the
        other's: neither can proceed, and PostgreSQL resolves it by aborting
        one of them. Nothing in the service locks this way — the test pins
        down why every code path must take all of its locks in a single
        ``get_locked`` call.
        """
        open_world(uow_factory)
        first_has_alice, second_has_bob = Event(), Event()

        def lock_in_two_steps(first: AccountReference, second: AccountReference, mine: Event, theirs: Event):
            def job() -> str:
                with uow_factory() as uow:
                    uow.accounts.get_locked({first})
                    mine.set()
                    theirs.wait(timeout=15)  # the other transaction now holds ITS first lock
                    uow.accounts.get_locked({second})  # blocks until PostgreSQL breaks the tie
                return "completed"

            return job

        outcomes = _in_parallel(
            [
                lock_in_two_steps(ALICE, BOB, first_has_alice, second_has_bob),
                lock_in_two_steps(BOB, ALICE, second_has_bob, first_has_alice),
            ]
        )

        errors = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]

        assert outcomes.count("completed") == 1  # the survivor
        assert len(errors) == 1  # the victim
        assert "deadlock" in str(errors[0]).lower()


class TestOnePostingPerOperation:
    def test_the_same_operation_sent_by_many_threads_posts_once(self, uow_factory, engine):
        world = open_world(uow_factory)
        command = PostJournalCommand(operation(), transfer_lines())

        results = _in_parallel(
            [lambda: PostJournalHandler(uow_factory()).handle(command) for _ in range(THREADS)]
        )

        verdicts = [result.verdict for result in results]
        assert verdicts.count(PostingVerdict.POSTED) == 1
        assert verdicts.count(PostingVerdict.DUPLICATE) == THREADS - 1
        assert balance(engine, ALICE) == 875  # moved once, not ten times
        assert balance(engine, BOB) == 100
        assert count(engine, "journal_entries") == world.entries + 1


class TestRowLocks:
    def test_a_row_lock_holds_other_postings_off_until_it_is_committed(
        self, uow_factory, engine
    ):
        open_world(uow_factory)
        locked, release = Event(), Event()

        def holder() -> str:
            with uow_factory() as uow:
                alice = uow.accounts.get_locked({ALICE})[ALICE]
                uow.accounts.save(alice.apply_lines((line(ALICE, Direction.DEBIT, 300),)))
                uow.flush()  # written, uncommitted, and the lock still held
                locked.set()
                release.wait(timeout=15)
                uow.commit()
            return "committed"

        def waiter() -> PostingVerdict:
            locked.wait(timeout=15)
            return _send(uow_factory, ALICE, BOB, 100)()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(holder), pool.submit(waiter)
            assert locked.wait(timeout=15)
            time.sleep(0.5)  # every chance to slip through if the lock were not held
            assert not second.done(), "a posting ran while another held the row lock"
            release.set()
            assert first.result(timeout=15) == "committed"
            assert second.result(timeout=15) is PostingVerdict.POSTED

        # The second posting started from the first one's COMMITTED balance.
        assert balance(engine, ALICE) == 600
        assert balance(engine, BOB) == 100
