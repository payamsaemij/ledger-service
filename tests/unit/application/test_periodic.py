"""The periodic loop: one pass every interval, and what a failing pass does to it.

Every background pass of the service — ending expired holds, publishing the
outbox, reconciling — runs through this loop, so its promises are tested
here once, on a pass of its own.
"""

import asyncio
import logging

import pytest

from app.application.ledger.periodic import run_periodic

LOGGER = "tests.periodic"


async def _run(outcomes: list, passes: int) -> tuple[int, list]:
    """Run the loop until ``passes`` passes ran; what each pass does is the next of ``outcomes``.

    The last outcome repeats for every pass after it. Returns how many passes
    ran and what ``after`` was shown.
    """
    ran = []

    def pass_():
        ran.append(None)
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
        while len(ran) < passes:
            await asyncio.sleep(0.001)
    finally:
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop
    return len(ran), reported


def _heard(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str, bool]]:
    """(level, message, carried a traceback) for each line the loop logged."""
    return [
        (record.levelno, record.getMessage(), record.exc_info is not None)
        for record in caplog.records
        if record.name == LOGGER
    ]


#: The first failure of a run: an error, with its traceback.
def first_failure() -> tuple[int, str, bool]:
    return (logging.ERROR, "a pass failed; retrying next interval", True)


#: The same failure going on: a warning, one line, no traceback.
def still_failing(error: type) -> tuple[int, str, bool]:
    return (
        logging.WARNING,
        f"a pass still failing ({error.__name__}); retrying next interval",
        False,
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
    assert _heard(caplog) == [first_failure()]


def test_the_same_failure_going_on_is_one_line_per_cycle(caplog: pytest.LogCaptureFixture) -> None:
    """A database that stays away must not bury the log under the same traceback."""
    away = ConnectionError("the database is away")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        ran, reported = asyncio.run(_run([away, away, away, "recovered"], passes=5))

    assert (ran, reported) == (5, ["recovered", "recovered"])
    assert _heard(caplog) == [
        first_failure(),
        still_failing(ConnectionError),
        still_failing(ConnectionError),
    ]


def test_a_pass_that_succeeds_ends_the_run_of_failures(caplog: pytest.LogCaptureFixture) -> None:
    """What fails again after the pass was well is a new failure, and gets its
    traceback; then it is the same failure going on."""
    bug = RuntimeError("a bug")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        asyncio.run(_run([bug, "well", bug], passes=4))

    assert _heard(caplog) == [first_failure(), first_failure(), still_failing(RuntimeError)]
