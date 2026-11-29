"""HTTP schemas of the reconciliation API: what one reconciliation found."""

from datetime import UTC, datetime

from pydantic import BaseModel

from app.application.ledger.maintenance.rebuild_balances import BalanceDiscrepancy
from app.application.ledger.maintenance.reconcile import Finding, ReconciliationReport
from app.application.ledger.ports import Backlogs


class FindingRead(BaseModel):
    """What one rule came to."""

    check: str
    violations: int
    #: The first few records that break it, by id or reference.
    examples: list[str]


class BacklogsRead(BaseModel):
    """What waits to be delivered or applied, and since when."""

    outbox_pending: int
    outbox_pending_since: datetime | None
    outbox_abandoned: int
    dead_letters_waiting: dict[str, int]
    dead_letters_waiting_since: datetime | None
    deferred_waiting: int
    deferred_waiting_since: datetime | None


class InTransitRead(BaseModel):
    """Money sent out through a payment rail and not settled by it yet."""

    balance: int
    transfers: int


class LedgerCountsRead(BaseModel):
    """How much of everything the ledger holds: the size of what was reconciled."""

    accounts: int
    journal_entries: int
    journal_lines: int
    posting_operations: dict[str, int]
    reservations: dict[str, int]
    dead_letters_replayed: int
    outbox_published_after_retry: int


class ReconciliationRead(BaseModel):
    """What one reconciliation of the whole ledger found."""

    started_at: datetime
    took_ms: int
    #: No rule is broken. What waits does not count against it.
    consistent: bool
    counts: LedgerCountsRead
    checks: list[FindingRead]
    backlogs: BacklogsRead
    in_transit: InTransitRead


class RepairedAccountRead(BaseModel):
    """An account whose projections were rebuilt."""

    account: str
    balance: int
    reserved: int


class RebuildRead(BaseModel):
    """What rebuilding the projections repaired, and how the ledger stands afterwards."""

    repaired: list[RepairedAccountRead]
    reconciliation: ReconciliationRead


def to_finding_read(finding: Finding) -> FindingRead:
    return FindingRead(
        check=finding.check, violations=finding.violations, examples=list(finding.examples)
    )


def to_reconciliation_read(report: ReconciliationReport) -> ReconciliationRead:
    return ReconciliationRead(
        started_at=_utc(report.started_at),
        took_ms=int(report.took_seconds * 1000),
        consistent=report.consistent,
        counts=LedgerCountsRead(
            accounts=report.counts.accounts,
            journal_entries=report.counts.journal_entries,
            journal_lines=report.counts.journal_lines,
            posting_operations=dict(report.counts.posting_operations),
            reservations=dict(report.counts.reservations),
            dead_letters_replayed=report.counts.dead_letters_replayed,
            outbox_published_after_retry=report.counts.outbox_published_after_retry,
        ),
        checks=[to_finding_read(finding) for finding in report.findings],
        backlogs=_backlogs(report.backlogs),
        in_transit=InTransitRead(
            balance=report.in_transit.balance, transfers=report.in_transit.transfers
        ),
    )


def to_rebuild_read(
    repaired: tuple[BalanceDiscrepancy, ...], report: ReconciliationReport
) -> RebuildRead:
    return RebuildRead(
        repaired=[
            RepairedAccountRead(
                account=str(gap.account), balance=gap.per_journal, reserved=gap.per_reservations
            )
            for gap in repaired
        ],
        reconciliation=to_reconciliation_read(report),
    )


def _backlogs(backlogs: Backlogs) -> BacklogsRead:
    return BacklogsRead(
        outbox_pending=backlogs.outbox_pending,
        outbox_pending_since=_utc(backlogs.outbox_pending_since),
        outbox_abandoned=backlogs.outbox_abandoned,
        dead_letters_waiting=dict(backlogs.dead_letters_waiting),
        dead_letters_waiting_since=_utc(backlogs.dead_letters_waiting_since),
        deferred_waiting=backlogs.deferred_waiting,
        deferred_waiting_since=_utc(backlogs.deferred_waiting_since),
    )


def _utc(moment: datetime | None) -> datetime | None:
    """The connection may hand back a timestamp in the server's zone; the API speaks UTC."""
    return None if moment is None else moment.astimezone(UTC)
