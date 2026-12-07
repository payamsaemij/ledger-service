"""Reconciling the ledger — proving that its records still add up.

Reconciliation is the offline counterpart of the checks every posting
makes online. Online, each posting proves — inside its own transaction —
that its entry balances and that the accounts can take it. Here the whole
ledger is compared with itself, table against table, after the fact:

- every account's stored ``balance`` is the net of its journal lines;
- every account's stored ``reserved`` is the sum of its ACTIVE holds;
- every account has, as its lines and its holds say, its available
  balance above its floor;
- every journal entry balances, and no entry stands without its lines;
- every entry and its operation record point at each other, so an
  operation was posted neither twice nor without its entry;
- every hold's audit trail ends where the hold is;
- every bank account the ledger holds was announced as provisioned exactly
  once, and nothing else was;
- the stored balances cancel out: what the ledger holds and is owed equals
  what it owes and has earned.

A broken rule is a finding. Reconciliation reports and changes nothing: a
findings list is never shortened by rewriting the journal, whose entries
are never touched. The one repair that is ever right to make is to the
projections, from the journal and the reservations, and that is
``RebuildBalancesHandler`` — run on its own, on purpose.

What merely waits is reported beside the findings without being one:
events still to be published, dead letters, status events waiting for
their account, and the money in transit to a payment rail. None of it
means the books are wrong; all of it is something an operator wants to see
go down to zero.

Nothing here takes a lock or writes, so reconciliation may run under a
serving ledger without holding a posting up.
"""

import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from app.application.ledger.periodic import run_periodic
from app.application.ledger.ports import (
    Backlogs,
    InTransit,
    LedgerCounts,
    ReconciliationQueries,
)

logger = logging.getLogger(__name__)

#: The rules reconciliation checks, by the name each finding carries.
BALANCE_PROJECTION = "balance_projection"
RESERVED_PROJECTION = "reserved_projection"
AVAILABLE_FLOOR = "available_floor"
BALANCED_ENTRIES = "balanced_entries"
OPERATION_LINK = "operation_link"
RESERVATION_TRACE = "reservation_trace"
PROVISIONING_ANNOUNCEMENTS = "provisioning_announcements"
TRIAL_BALANCE = "trial_balance"

CHECKS = (
    BALANCE_PROJECTION,
    RESERVED_PROJECTION,
    AVAILABLE_FLOOR,
    BALANCED_ENTRIES,
    OPERATION_LINK,
    RESERVATION_TRACE,
    PROVISIONING_ANNOUNCEMENTS,
    TRIAL_BALANCE,
)

#: How many offending records a finding names, at most.
EXAMPLES_SHOWN = 10


@dataclass(frozen=True, slots=True)
class Finding:
    """What one rule came to."""

    check: str
    #: How many records break the rule; ``0`` when the ledger keeps it.
    violations: int
    #: The first few records that do, by id or reference.
    examples: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    """What one reconciliation of the whole ledger found."""

    started_at: datetime
    took_seconds: float
    #: The size of what was reconciled.
    counts: LedgerCounts
    findings: tuple[Finding, ...]
    #: What waits to be delivered or applied.
    backlogs: Backlogs
    in_transit: InTransit

    @property
    def consistent(self) -> bool:
        """No rule is broken. What waits does not count against it."""
        return all(finding.violations == 0 for finding in self.findings)

    @property
    def broken(self) -> tuple[Finding, ...]:
        """The findings that broke their rule."""
        return tuple(finding for finding in self.findings if finding.violations)


class ReconcileLedgerHandler:
    """Asks the ledger's records whether they still add up; changes nothing."""

    def __init__(self, queries: ReconciliationQueries) -> None:
        self._queries = queries

    def reconcile(self) -> ReconciliationReport:
        """Check every rule and say what came of each."""
        started_at = datetime.now(UTC)
        started = time.perf_counter()
        gaps = self._queries.projection_gaps()
        findings = (
            _finding(
                BALANCE_PROJECTION,
                (str(gap.account) for gap in gaps if gap.balance != gap.per_journal),
            ),
            _finding(
                RESERVED_PROJECTION,
                (str(gap.account) for gap in gaps if gap.reserved != gap.per_reservations),
            ),
            _finding(
                AVAILABLE_FLOOR,
                (
                    str(gap.account)
                    for gap in gaps
                    # By what the sources say the account has: a row below its
                    # floor cannot be stored, but the journal can put it there.
                    if gap.per_journal - gap.per_reservations < gap.min_balance
                ),
            ),
            _finding(
                BALANCED_ENTRIES,
                (str(entry.entry_id) for entry in self._queries.unbalanced_entries()),
            ),
            self._operation_link(),
            _finding(
                RESERVATION_TRACE,
                (
                    str(reservation_id)
                    for reservation_id in self._queries.reservations_without_trace()
                ),
            ),
            self._provisioning(),
            _finding(
                TRIAL_BALANCE,
                (f"{gap.currency}: {gap.difference}" for gap in self._queries.trial_balance()),
            ),
        )
        return ReconciliationReport(
            started_at=started_at,
            took_seconds=time.perf_counter() - started,
            counts=self._queries.counts(),
            findings=findings,
            backlogs=self._queries.backlogs(),
            in_transit=self._queries.in_transit(),
        )

    def _operation_link(self) -> Finding:
        gaps = self._queries.operation_link_gaps()
        broken = [
            f"entry {entry_id} has no operation" for entry_id in gaps.entries_without_operation
        ]
        broken += [
            f"operation {operation_id} points at another operation's entry"
            for operation_id in gaps.operations_pointing_elsewhere
        ]
        return Finding(OPERATION_LINK, len(broken), tuple(broken[:EXAMPLES_SHOWN]))

    def _provisioning(self) -> Finding:
        gaps = self._queries.provisioning_gaps()
        broken = [
            f"bank account {account} is held but was never announced"
            for account in gaps.held_not_announced
        ]
        broken += [
            f"bank account {account} is announced but not held"
            for account in gaps.announced_not_held
        ]
        broken += [
            f"bank account {account} is announced more than once"
            for account in gaps.announced_more_than_once
        ]
        return Finding(PROVISIONING_ANNOUNCEMENTS, len(broken), tuple(broken[:EXAMPLES_SHOWN]))


def _finding(check: str, broken: Iterable[str]) -> Finding:
    """Count what breaks the rule, naming the first few."""
    shown: list[str] = []
    violations = 0
    for example in broken:
        violations += 1
        if len(shown) < EXAMPLES_SHOWN:
            shown.append(example)
    return Finding(check=check, violations=violations, examples=tuple(shown))


class ReconciliationState:
    """What the service remembers of reconciliation: the last report, and how many runs failed.

    One object, read by the metrics and the report endpoint, written by the
    periodic pass and by an operator who asks for a run. A report is
    replaced whole, so a reader never sees half of one.
    """

    def __init__(self, handler: ReconcileLedgerHandler) -> None:
        self._handler = handler
        self._report: ReconciliationReport | None = None
        self._failed_runs = 0

    @property
    def report(self) -> ReconciliationReport | None:
        """The last report that completed; ``None`` until one has."""
        return self._report

    @property
    def failed_runs(self) -> int:
        """Runs this process could not finish — the database was unreachable, say."""
        return self._failed_runs

    def run(self) -> ReconciliationReport:
        """Reconcile now and remember what it found.

        A run that fails is counted and raised: the previous report stays,
        and says by its age that it is old.
        """
        try:
            report = self._handler.reconcile()
        except Exception:
            self._failed_runs += 1
            raise
        self._report = report
        return report

    async def run_forever(self, interval_seconds: float) -> None:
        """The periodic lifespan task: one reconciliation every interval, forever."""

        def announce(report: ReconciliationReport) -> None:
            if report.consistent:
                logger.info(
                    "the ledger is consistent",
                    extra={
                        "accounts": report.counts.accounts,
                        "journal_entries": report.counts.journal_entries,
                        "duration_ms": round(report.took_seconds * 1000),
                    },
                )
            else:
                # Which rule is broken and by how many records. The records
                # themselves are read from the ledger (``GET /reconciliation``).
                logger.error(
                    "the ledger is inconsistent",
                    extra={
                        "broken": [
                            {"check": finding.check, "violations": finding.violations}
                            for finding in report.broken
                        ]
                    },
                )

        await run_periodic(
            self.run,
            interval_seconds,
            logger=logger,
            name="reconciliation cycle",
            after=announce,
        )


__all__ = [
    "CHECKS",
    "Finding",
    "ReconcileLedgerHandler",
    "ReconciliationReport",
    "ReconciliationState",
]
