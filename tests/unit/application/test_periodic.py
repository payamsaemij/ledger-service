"""The periodic loop: one pass every interval, and what a failing pass does to it.

Every background pass of the service — ending expired holds, publishing the
outbox, reconciling — runs through this loop, so its promises are tested
here once, on a pass of its own.
"""

import asyncio
import logging
import threading

import pytest

from app.application.ledger.periodic import run_periodic

LOGGER = "tests.periodic"


async def _run(outcomes: list, passes: int) -> tuple[int, list]:
    """Run the loop through ``passes`` passes, each dealt with to the end.

    What each pass does is the next of ``outcomes``; the last outcome
    repeats. A pass that is in flight when the loop is stopped is left its
    outcome to keep (it is not the loop's to log any more), so one more pass
    is started after the last and holds the loop until the test has stopped
    it: only then is every pass under test finished with. Returns how many
    passes ran and what ``after`` was shown.
    """
    ran: list[int] = []
    release = threading.Event()

    def pass_() -> object:
        ran.append(len(ran))
        if len(ran) > passes:
            release.wait(timeout=10)
            return "the pass that held the loop"
        outcome = outcomes[min(len(ran) - 1, len(outcomes) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    reported: list = []
    loop = asyncio.ensure_future(
        run_periodic(
            pass_, 0.001, logger=logging.getLogger(LOGGER), name="a pass", after=reported.append
        )
    )
    try:
        # The holding pass starting means the loop has dealt with the passes
        # before it — logged them, and shown their results.
        while len(ran) <= passes:
            await asyncio.sleep(0.001)
    finally:
        loop.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await loop
    return passes, reported


def _heard(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str, str]]:
    """(level, message, task) for each line the loop logged."""
    return [
        (record.levelno, record.getMessage(), record.task)
        for record in caplog.records
        if record.name == LOGGER
    ]


def _logged(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == LOGGER]


#: The first failure of a run: an error, with its traceback.
FIRST_FAILURE = (logging.ERROR, "a periodic pass failed; it is tried again next interval", "a pass")

#: The same failure going on: a warning, one line, without the traceback.
STILL_FAILING = (
    logging.WARNING,
    "a periodic pass is still failing; it is tried again next interval",
    "a pass",
)


def test_nothing_runs_before_the_first_interval_and_then_one_pass_per_interval(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger=LOGGER):
        ran, reported = asyncio.run(_run([1, 2, 3, 0], passes=4))

    assert (ran, reported) == (4, [1, 2, 3, 0])
    assert _heard(caplog) == []


def test_a_failing_pass_is_logged_with_its_traceback_and_the_next_interval_runs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger=LOGGER):
        ran, reported = asyncio.run(_run([RuntimeError("a bug"), "recovered"], passes=3))

    assert (ran, reported) == (3, ["recovered", "recovered"])
    assert _heard(caplog) == [FIRST_FAILURE]
    assert _logged(caplog)[0].exc_info[0] is RuntimeError


def test_the_same_failure_going_on_is_one_line_per_cycle(caplog: pytest.LogCaptureFixture) -> None:
    """A database that stays away must not bury the log under the same traceback."""
    away = ConnectionError("the database is away")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        ran, reported = asyncio.run(_run([away, away, away, "recovered"], passes=5))

    assert (ran, reported) == (5, ["recovered", "recovered"])
    assert _heard(caplog) == [FIRST_FAILURE, STILL_FAILING, STILL_FAILING]
    # Each line still names what fails, without the traceback a warning does not carry.
    assert [record.exc_info[0] for record in _logged(caplog)] == [ConnectionError] * 3


def test_a_pass_that_succeeds_ends_the_run_of_failures(caplog: pytest.LogCaptureFixture) -> None:
    """What fails again after the pass was well is a new failure, and gets its
    traceback; then it is the same failure going on."""
    bug = RuntimeError("a bug")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        asyncio.run(_run([bug, "well", bug], passes=4))

    assert _heard(caplog) == [FIRST_FAILURE, FIRST_FAILURE, STILL_FAILING]


def test_stopping_waits_for_the_pass_in_flight_and_leaves_it_unjudged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Shutdown does not cut a pass short. The loop ends only once the pass
    that was running has finished, and what came of it is logged by nobody:
    the process is on its way out."""

    async def stop_while_a_pass_is_in_flight() -> None:
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        def a_pass() -> None:
            started.set()
            release.wait(timeout=10)
            finished.set()
            raise RuntimeError("failed while the service was stopping")

        loop = asyncio.ensure_future(
            run_periodic(a_pass, 0.001, logger=logging.getLogger(LOGGER), name="a pass")
        )
        while not started.is_set():
            await asyncio.sleep(0.001)

        loop.cancel()
        try:
            await asyncio.sleep(0.05)
            assert not loop.done() and not finished.is_set()  # it waits for the pass
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await loop
        assert finished.is_set()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        asyncio.run(stop_while_a_pass_is_in_flight())

    assert _heard(caplog) == []
