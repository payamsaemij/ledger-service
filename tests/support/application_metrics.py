"""The ledger's own metrics, as the standard lets a service keep them.

The standard that says what every service must expose lets each count its
own work beside it (banking-observability, ``docs/standards/metrics.md``).
This says what the ledger counts, for the test that holds ``/metrics`` to
the standard, and keeps a recorder for the tests of the use cases that
report to it.
"""

from app.infrastructure.application_metrics import OUTCOMES
from app.infrastructure.instrumentation import OTHER

#: Every metric of the ledger's own, and the labels it may carry — and no others.
APPLICATION_METRICS: dict[str, frozenset[str]] = {
    "ledger_posting_operations": frozenset({"outcome"}),
}

#: Every series of the ledger's own: each outcome, and ``other``.
SERIES = (*OUTCOMES, OTHER)


class RecordingMetrics:
    """``PostingMetrics`` for the tests: it remembers, in order, what it was told."""

    def __init__(self) -> None:
        self.outcomes: list[str] = []

    def counted(self, outcome: str) -> None:
        self.outcomes.append(outcome)
