"""The ledger's own metrics: what it counts of the postings it answers.

The standard lets a service count its own work beside the metrics every
service answers (banking-observability, ``docs/standards/metrics.md``). The
counts are kept by ``prometheus-client`` in the registry of the application,
so one scrape reads both. Nothing is read from the database: the series are
there from the first scrape, at zero, and still answer while the database is
down. A restart begins the counts again — Prometheus reads a counter that
starts over as a reset, never as a fall.

A refusal by the state of an account is an outcome here, never an error:
``INSUFFICIENT_FUNDS`` and ``ACCOUNT_INELIGIBLE`` are answers the ledger
gives to valid requests. What failed is said by the standard's own metrics,
``http_requests_total`` by the class of the status and ``db_errors_total``.
"""

from prometheus_client import Counter

from app.application.ledger.posting import PostingVerdict
from app.infrastructure.instrumentation import OTHER, Instrumentation

#: The outcomes a posting is counted under: every verdict the contract has.
OUTCOMES = tuple(verdict.value for verdict in PostingVerdict)


class PostingCounters:
    """``PostingMetrics``: one series per outcome of a posting, on the registry of the application."""

    def __init__(self, instrumentation: Instrumentation) -> None:
        self._instrumentation = instrumentation
        self.operations: Counter = Counter(
            "ledger_posting_operations",
            "Operations the ledger answered, by outcome. POSTED: an entry was written."
            " INSUFFICIENT_FUNDS and ACCOUNT_INELIGIBLE: a valid request refused by the"
            " state of an account it touches, which is an answer and not an error."
            " DUPLICATE: the operation id was recorded already and the recorded outcome"
            " was answered again; nothing was written. Never decreases.",
            ["outcome"],
            registry=instrumentation.registry,
        )
        # Every series is in the first scrape, at zero: an absent series is
        # never mistaken for one.
        for outcome in (*OUTCOMES, OTHER):
            self.operations.labels(outcome=outcome)

    def counted(self, outcome: str) -> None:
        """One more operation answered with ``outcome``; one outside the known ones is ``other``."""
        known = outcome if outcome in OUTCOMES else OTHER
        self._instrumentation.record(self._count, known)

    def _count(self, outcome: str) -> None:
        self.operations.labels(outcome=outcome).inc()
