"""The operational metrics, in the Prometheus text exposition format.

Every number is a reading of what the service already knows: its last
reconciliation report, the consumer's last lag measurement and the state of
its database connection pool. Nothing is computed for a scrape, so a scrape
never waits on the database — and still answers while the database is down,
which is when the metrics matter most. The report is at most one
reconciliation interval old; what an operator wants right now is the
reconciliation endpoint's.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from app.application.ledger.events.ports import Failure
from app.application.ledger.maintenance.reconcile import CHECKS, ReconciliationReport
from app.infrastructure.events.consumer import LagSample

#: What the Prometheus text format is served as.
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

#: The outcomes a posting can have: one metric series for each, always
#: present, so an absent series is never mistaken for zero.
POSTING_OUTCOMES = ("POSTED", "INSUFFICIENT_FUNDS", "ACCOUNT_INELIGIBLE")

#: The reasons a message can be given up on, likewise.
DEAD_LETTER_REASONS = tuple(failure.value for failure in Failure)


@dataclass(frozen=True, slots=True)
class Metric:
    """One metric: its name, what it measures, its type and its readings."""

    name: str
    help: str
    #: ``gauge`` or ``counter``.
    type: str
    #: ``(labels, value)``: one reading per set of label values.
    samples: tuple[tuple[Mapping[str, str], int | float], ...]


@dataclass(frozen=True, slots=True)
class PoolReadings:
    """The database connection pool as it stands."""

    idle: int
    checked_out: int


def operational_metrics(
    report: ReconciliationReport | None,
    *,
    failed_runs: int,
    lag: LagSample | None,
    pool: PoolReadings,
) -> list[Metric]:
    """The metrics, from what the service remembers.

    ``report`` is ``None`` until a reconciliation has completed in this
    process: everything it would have said is left out then, rather than
    invented.
    """
    metrics = [
        Metric(
            "ledger_reconciliation_failed_runs_total",
            "Reconciliations this process could not finish.",
            "counter",
            (({}, failed_runs),),
        )
    ]
    if report is not None:
        metrics += _of_the_report(report)
    if lag is not None:
        metrics += [
            Metric(
                "ledger_kafka_consumer_lag",
                "Messages on its topic that the consumer's group has not committed past.",
                "gauge",
                (({}, lag.messages),),
            ),
            Metric(
                "ledger_kafka_consumer_lag_timestamp_seconds",
                "When the consumer lag was last measured, as a Unix time.",
                "gauge",
                (({}, lag.sampled_at.timestamp()),),
            ),
        ]
    metrics.append(
        Metric(
            "ledger_db_pool_connections",
            "Database connections, by whether a request holds them.",
            "gauge",
            (({"state": "idle"}, pool.idle), ({"state": "checked_out"}, pool.checked_out)),
        )
    )
    return metrics


def render(metrics: Iterable[Metric]) -> str:
    """The metrics in the Prometheus text format."""
    lines: list[str] = []
    for metric in metrics:
        lines.append(f"# HELP {metric.name} {_escape_help(metric.help)}")
        lines.append(f"# TYPE {metric.name} {metric.type}")
        for labels, value in sorted(metric.samples, key=lambda sample: sorted(sample[0].items())):
            shown = ",".join(
                f'{name}="{_escape_label(str(label))}"' for name, label in sorted(labels.items())
            )
            series = f"{metric.name}{{{shown}}}" if shown else metric.name
            lines.append(f"{series} {_number(value)}")
    return "\n".join(lines) + "\n"


def _of_the_report(report: ReconciliationReport) -> list[Metric]:
    backlogs, counts = report.backlogs, report.counts
    as_of = report.started_at
    return [
        Metric(
            "ledger_reconciliation_violations",
            "Records breaking each rule of the ledger, as the last reconciliation found them.",
            "gauge",
            tuple(({"check": check}, _violations(report, check)) for check in CHECKS),
        ),
        Metric(
            "ledger_reconciliation_last_run_timestamp_seconds",
            "When the ledger was last reconciled, as a Unix time.",
            "gauge",
            (({}, as_of.timestamp()),),
        ),
        Metric(
            "ledger_reconciliation_last_run_duration_seconds",
            "How long the last reconciliation took.",
            "gauge",
            (({}, report.took_seconds),),
        ),
        Metric(
            "ledger_posting_operations_total",
            "Posting operations recorded, by what the ledger decided. Never decreases.",
            "counter",
            tuple(
                ({"outcome": outcome}, counts.posting_operations.get(outcome, 0))
                for outcome in POSTING_OUTCOMES
            ),
        ),
        Metric(
            "ledger_accounts",
            "Ledger accounts: the customers' and the ledger's own.",
            "gauge",
            (({}, counts.accounts),),
        ),
        Metric(
            "ledger_journal_entries",
            "Journal entries posted since the beginning.",
            "gauge",
            (({}, counts.journal_entries),),
        ),
        Metric(
            "ledger_outbox_events_pending",
            "Events the ledger recorded and the broker has not taken yet.",
            "gauge",
            (({}, backlogs.outbox_pending),),
        ),
        Metric(
            "ledger_outbox_events_pending_for_seconds",
            "How long the oldest event still to be published has waited.",
            "gauge",
            (({}, _waited(backlogs.outbox_pending_since, as_of)),),
        ),
        Metric(
            "ledger_outbox_events_abandoned",
            "Events the publisher set aside, until an operator re-queues them.",
            "gauge",
            (({}, backlogs.outbox_abandoned),),
        ),
        Metric(
            "ledger_outbox_events_published_after_retry_total",
            "Events that went out after at least one failed attempt. Never decreases.",
            "counter",
            (({}, counts.outbox_published_after_retry),),
        ),
        Metric(
            "ledger_dead_letters_waiting",
            "Messages the consumer gave up on that no replay has taken yet,"
            " by why they were given up on.",
            "gauge",
            tuple(
                ({"failure": reason}, backlogs.dead_letters_waiting.get(reason, 0))
                for reason in DEAD_LETTER_REASONS
            ),
        ),
        Metric(
            "ledger_dead_letters_waiting_for_seconds",
            "How long the oldest dead letter has waited for a replay.",
            "gauge",
            (({}, _waited(backlogs.dead_letters_waiting_since, as_of)),),
        ),
        Metric(
            "ledger_dead_letters_replayed_total",
            "Dead letters a replay took. Never decreases.",
            "counter",
            (({}, counts.dead_letters_replayed),),
        ),
        Metric(
            "ledger_deferred_account_events_waiting",
            "Status events waiting for the account they name to be opened.",
            "gauge",
            (({}, backlogs.deferred_waiting),),
        ),
        Metric(
            "ledger_deferred_account_events_waiting_for_seconds",
            "How long the oldest status event still waiting has waited.",
            "gauge",
            (({}, _waited(backlogs.deferred_waiting_since, as_of)),),
        ),
        Metric(
            "ledger_in_transit_balance",
            "Rials sent out through a payment rail and not settled by it yet.",
            "gauge",
            (({}, report.in_transit.balance),),
        ),
        Metric(
            "ledger_external_transfers_posted",
            "External transfers posted. Nothing in the ledger settles them.",
            "gauge",
            (({}, report.in_transit.transfers),),
        ),
    ]


def _violations(report: ReconciliationReport, check: str) -> int:
    return next(finding.violations for finding in report.findings if finding.check == check)


def _waited(since: datetime | None, as_of: datetime) -> int:
    """Seconds since ``since``, as of the report; nothing waits for no time."""
    return 0 if since is None else max(0, int((as_of - since).total_seconds()))


def _escape_help(text: str) -> str:
    """A help text, as the format needs it."""
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _escape_label(text: str) -> str:
    """A label value: like a help text, and its quotes too."""
    return _escape_help(text).replace('"', '\\"')


def _number(value: int | float) -> str:
    return str(value) if isinstance(value, int) else repr(float(value))
