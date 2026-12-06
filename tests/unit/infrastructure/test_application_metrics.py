"""The ledger's own counters, held to the metrics standard.

Nothing of the platform is needed: the registry is one application's own,
read as a scrape reads it.
"""

import pytest
from prometheus_client import generate_latest

from app.application.ledger.posting import PostingVerdict
from app.infrastructure import instrumentation as instrumentation_module
from app.infrastructure.application_metrics import OUTCOMES, PostingCounters
from app.infrastructure.instrumentation import OTHER, Instrumentation
from tests.support.application_metrics import SERIES
from tests.support.metrics import sample

POSTED, INSUFFICIENT_FUNDS, ACCOUNT_INELIGIBLE, DUPLICATE = OUTCOMES


def _counters() -> tuple[PostingCounters, Instrumentation]:
    instrumentation = Instrumentation()
    return PostingCounters(instrumentation), instrumentation


def _answered(instrumentation: Instrumentation, outcome: str) -> float | None:
    """What a scrape would read for one outcome; ``None`` when the series is not there."""
    return sample(
        generate_latest(instrumentation.registry).decode(),
        "ledger_posting_operations",
        outcome=outcome,
    )


def test_the_outcomes_are_the_verdicts_of_the_published_contract() -> None:
    assert OUTCOMES == tuple(verdict.value for verdict in PostingVerdict)


def test_every_outcome_has_its_series_at_zero_before_anything_was_answered() -> None:
    """An absent series must never be mistaken for zero."""
    _, instrumentation = _counters()

    assert {_answered(instrumentation, outcome) for outcome in SERIES} == {0}


def test_each_answer_is_counted_once_under_its_outcome() -> None:
    counters, instrumentation = _counters()

    counters.counted(POSTED)
    counters.counted(POSTED)
    counters.counted(INSUFFICIENT_FUNDS)

    assert _answered(instrumentation, POSTED) == 2
    assert _answered(instrumentation, INSUFFICIENT_FUNDS) == 1
    assert _answered(instrumentation, DUPLICATE) == 0  # still there, still zero


def test_an_outcome_outside_the_known_ones_is_counted_as_other() -> None:
    counters, instrumentation = _counters()

    counters.counted("SOMETHING_NEW")

    assert (_answered(instrumentation, OTHER), _answered(instrumentation, "SOMETHING_NEW")) == (1, None)


def test_two_applications_never_mix_their_counts() -> None:
    first, first_instrumentation = _counters()
    second, second_instrumentation = _counters()

    first.counted(POSTED)

    assert _answered(first_instrumentation, POSTED) == 1
    assert _answered(second_instrumentation, POSTED) == 0


def test_a_broken_counter_is_logged_once_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        def labels(self, **values):
            raise ValueError("the counter is broken")

    complaints: list[tuple] = []
    monkeypatch.setattr(instrumentation_module.logger, "exception", lambda *said: complaints.append(said))
    counters, _ = _counters()
    counters.operations = Broken()

    counters.counted(POSTED)
    counters.counted(POSTED)

    assert len(complaints) == 1
