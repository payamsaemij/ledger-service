"""ReconcileLedgerHandler and ReconciliationState — the rules and the report (a fake ledger).

What each rule's question means against real rows is covered by the
integration suite; these tests pin what the use case does with the
answers: which rule a broken record is reported under, what the report
says about a ledger that merely has things waiting, and what the service
remembers of its runs.
"""

import asyncio
import logging
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.application.ledger.maintenance.reconcile import (
    AVAILABLE_FLOOR,
    BALANCE_PROJECTION,
    BALANCED_ENTRIES,
    CHECKS,
    EXAMPLES_SHOWN,
    OPERATION_LINK,
    PROVISIONING_ANNOUNCEMENTS,
    RESERVATION_TRACE,
    RESERVED_PROJECTION,
    TRIAL_BALANCE,
    ReconcileLedgerHandler,
    ReconciliationState,
)
from app.application.ledger.ports import (
    Backlogs,
    InTransit,
    LedgerCounts,
    OperationLinkGaps,
    ProjectionGap,
    ProvisioningGaps,
    TrialGap,
    UnbalancedEntry,
)
from tests.support.ledger import ALICE, BOB

LOGGER = "app.application.ledger.maintenance.reconcile"
NOTHING_WAITING = Backlogs(
    outbox_pending=0,
    outbox_pending_since=None,
    outbox_abandoned=0,
    dead_letters_waiting={},
    dead_letters_waiting_since=None,
    deferred_waiting=0,
    deferred_waiting_since=None,
)
NOTHING_TO_COUNT = LedgerCounts(
    accounts=0,
    journal_entries=0,
    journal_lines=0,
    posting_operations={},
    reservations={},
    dead_letters_replayed=0,
    outbox_published_after_retry=0,
)


def _gap(account=ALICE, *, balance=0, per_journal=0, reserved=0, per_reservations=0, floor=0):
    return ProjectionGap(account, balance, per_journal, reserved, per_reservations, floor)


def _entry() -> UnbalancedEntry:
    return UnbalancedEntry(uuid4(), f"{uuid4()}:execute", 100, 90)


class FakeLedger:
    """The ledger's records as reconciliation asks about them.

    Answered from whatever the test put in.
    """

    def __init__(self, **answers) -> None:
        self.answers = {
            "gaps": (),
            "unbalanced": (),
            "links": OperationLinkGaps((), ()),
            "untraced": (),
            "provisioning": ProvisioningGaps((), (), ()),
            "trial": (),
            "backlogs": NOTHING_WAITING,
            "in_transit": InTransit(0, 0),
            "counts": NOTHING_TO_COUNT,
            **answers,
        }
        self.answer_with: Exception | None = None  # raised instead of the first answer

    def projection_gaps(self):
        if self.answer_with is not None:
            raise self.answer_with
        return self.answers["gaps"]

    def unbalanced_entries(self):
        return self.answers["unbalanced"]

    def operation_link_gaps(self):
        return self.answers["links"]

    def reservations_without_trace(self):
        return self.answers["untraced"]

    def provisioning_gaps(self):
        return self.answers["provisioning"]

    def trial_balance(self):
        return self.answers["trial"]

    def backlogs(self):
        return self.answers["backlogs"]

    def in_transit(self):
        return self.answers["in_transit"]

    def counts(self):
        return self.answers["counts"]


def _reconciled(**answers):
    return ReconcileLedgerHandler(FakeLedger(**answers)).reconcile()


def _finding(report, check: str):
    (found,) = [finding for finding in report.findings if finding.check == check]
    return found


def test_a_ledger_where_nothing_is_wrong_is_consistent() -> None:
    report = _reconciled()

    assert report.consistent
    assert report.broken == ()
    assert all((finding.violations, finding.examples) == (0, ()) for finding in report.findings)


def test_every_rule_is_checked_by_name() -> None:
    assert tuple(finding.check for finding in _reconciled().findings) == CHECKS
    assert len(CHECKS) == 8


def test_an_account_whose_balance_is_not_what_its_lines_add_up_to_is_reported() -> None:
    drifted = _gap(ALICE, balance=900, per_journal=875)

    report = _reconciled(gaps=(drifted,))

    finding = _finding(report, BALANCE_PROJECTION)
    assert (finding.violations, finding.examples) == (1, (str(ALICE),))
    assert report.broken == (finding,)


def test_an_account_that_does_not_hold_what_its_holds_say_is_reported() -> None:
    drifted = _gap(BOB, balance=1_000, per_journal=1_000, reserved=100, per_reservations=300)

    finding = _finding(_reconciled(gaps=(drifted,)), RESERVED_PROJECTION)

    assert (finding.violations, finding.examples) == (1, (str(BOB),))


def test_an_account_that_has_less_than_its_floor_is_reported_by_what_its_sources_say() -> None:
    """The row claims 1,000; its lines and holds say it has 350 of a 500 floor."""
    below = _gap(ALICE, balance=1_000, per_journal=400, reserved=50, per_reservations=50, floor=500)

    finding = _finding(_reconciled(gaps=(below,)), AVAILABLE_FLOOR)

    assert (finding.violations, finding.examples) == (1, (str(ALICE),))


def test_one_account_can_break_several_rules_at_once() -> None:
    wrong_thrice = _gap(
        ALICE, balance=900, per_journal=875, reserved=0, per_reservations=25, floor=950
    )

    report = _reconciled(gaps=(wrong_thrice,))

    assert {finding.check for finding in report.broken} == {
        BALANCE_PROJECTION,
        RESERVED_PROJECTION,
        AVAILABLE_FLOOR,
    }
    assert all(finding.examples == (str(ALICE),) for finding in report.broken)
    assert not report.consistent


def test_an_entry_that_does_not_balance_is_reported_by_its_id() -> None:
    entry = _entry()

    finding = _finding(_reconciled(unbalanced=(entry,)), BALANCED_ENTRIES)

    assert (finding.violations, finding.examples) == (1, (str(entry.entry_id),))


def test_an_entry_and_an_operation_that_do_not_belong_to_each_other_are_both_reported() -> None:
    entry_id, operation_id = uuid4(), f"{uuid4()}:execute"

    finding = _finding(
        _reconciled(links=OperationLinkGaps((entry_id,), (operation_id,))), OPERATION_LINK
    )

    assert (finding.violations, finding.examples) == (
        2,
        (
            f"entry {entry_id} has no operation",
            f"operation {operation_id} points at another operation's entry",
        ),
    )


def test_a_hold_whose_audit_trail_does_not_end_where_the_hold_is_is_reported() -> None:
    reservation_id = uuid4()

    finding = _finding(_reconciled(untraced=(reservation_id,)), RESERVATION_TRACE)

    assert (finding.violations, finding.examples) == (1, (str(reservation_id),))


def test_a_bank_account_announced_any_other_way_than_exactly_once_is_reported() -> None:
    never, ghost, twice = uuid4(), uuid4(), uuid4()

    finding = _finding(
        _reconciled(provisioning=ProvisioningGaps((never,), (ghost,), (twice,))),
        PROVISIONING_ANNOUNCEMENTS,
    )

    assert (finding.violations, finding.examples) == (
        3,
        (
            f"bank account {never} is held but was never announced",
            f"bank account {ghost} is announced but not held",
            f"bank account {twice} is announced more than once",
        ),
    )


def test_balances_that_do_not_cancel_out_are_reported_with_the_difference() -> None:
    finding = _finding(_reconciled(trial=(TrialGap("IRR", 500),)), TRIAL_BALANCE)

    assert (finding.violations, finding.examples) == (1, ("IRR: 500",))


def test_a_finding_names_only_the_first_records_that_break_its_rule() -> None:
    unbalanced = tuple(_entry() for _ in range(EXAMPLES_SHOWN + 2))

    finding = _finding(_reconciled(unbalanced=unbalanced), BALANCED_ENTRIES)

    assert finding.violations == EXAMPLES_SHOWN + 2
    assert finding.examples == tuple(str(entry.entry_id) for entry in unbalanced[:EXAMPLES_SHOWN])


def test_what_waits_is_reported_without_counting_against_the_ledger() -> None:
    """A broker that is down delays announcing; it does not make the books wrong."""
    since = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    waiting = Backlogs(
        outbox_pending=3,
        outbox_pending_since=since,
        outbox_abandoned=1,
        dead_letters_waiting={"UNPROCESSABLE": 2, "RETRIES_EXHAUSTED": 1},
        dead_letters_waiting_since=since,
        deferred_waiting=1,
        deferred_waiting_since=since,
    )

    report = _reconciled(backlogs=waiting, in_transit=InTransit(2_000, 4))

    assert report.consistent
    assert (report.backlogs, report.in_transit) == (waiting, InTransit(2_000, 4))


def test_the_report_says_how_much_was_reconciled_and_when() -> None:
    counts = LedgerCounts(
        accounts=7,
        journal_entries=12,
        journal_lines=30,
        posting_operations={"POSTED": 11, "INSUFFICIENT_FUNDS": 1},
        reservations={"ACTIVE": 1, "CAPTURED": 2},
        dead_letters_replayed=0,
        outbox_published_after_retry=0,
    )

    report = _reconciled(counts=counts)

    assert report.counts == counts
    assert report.started_at.utcoffset() is not None
    assert report.took_seconds >= 0


def _loop(monkeypatch: pytest.MonkeyPatch, sleeps: list, *, runs: int) -> None:
    """Let the periodic loop run ``runs`` times, then shut the application down."""

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == runs:
            raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", sleep)


class TestWhatTheServiceRemembers:
    def test_before_the_first_run_there_is_no_report(self) -> None:
        assert ReconciliationState(ReconcileLedgerHandler(FakeLedger())).report is None

    def test_a_run_is_remembered(self) -> None:
        state = ReconciliationState(ReconcileLedgerHandler(FakeLedger()))

        report = state.run()

        assert state.report is report
        assert state.failed_runs == 0

    def test_a_run_that_fails_is_counted_and_leaves_the_previous_report_in_place(self) -> None:
        ledger = FakeLedger()
        state = ReconciliationState(ReconcileLedgerHandler(ledger))
        first = state.run()
        ledger.answer_with = ConnectionError("the database is down")

        with pytest.raises(ConnectionError, match="the database is down"):
            state.run()

        assert (state.report, state.failed_runs) == (first, 1)

    def test_the_loop_reconciles_every_interval_and_goes_on_after_a_failure(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        sleeps: list = []
        outcomes = [
            ConnectionError("the database is down"),
            None,
        ]  # the first run fails, the next answers

        class UpAndDown(FakeLedger):
            def projection_gaps(self):
                self.answer_with = outcomes.pop(0) if outcomes else None
                return super().projection_gaps()

        _loop(monkeypatch, sleeps, runs=3)
        state = ReconciliationState(ReconcileLedgerHandler(UpAndDown()))

        with caplog.at_level(logging.INFO, logger=LOGGER):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(state.run_forever(5))

        assert sleeps == [5, 5, 5]  # one run per interval, after each sleep
        assert (state.failed_runs, state.report is not None) == (1, True)  # the loop never died
        (failed,) = [
            record
            for record in caplog.records
            if record.getMessage() == "a periodic pass failed; it is tried again next interval"
        ]
        # The line says which pass failed, and with what.
        assert (failed.levelno, failed.task) == (logging.ERROR, "reconciliation cycle")
        assert failed.exc_info[0] is ConnectionError

    @pytest.mark.parametrize(
        ("gaps", "announced"),
        [
            ((), "the ledger is consistent"),
            ((_gap(ALICE, balance=1, per_journal=0),), "the ledger is inconsistent"),
        ],
        ids=["a consistent ledger", "a broken one"],
    )
    def test_what_a_run_found_is_announced(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        gaps,
        announced: str,
    ) -> None:
        _loop(monkeypatch, [], runs=2)  # the first pass runs after one interval
        state = ReconciliationState(ReconcileLedgerHandler(FakeLedger(gaps=gaps)))

        with caplog.at_level(logging.INFO, logger=LOGGER):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(state.run_forever(5))

        (line,) = [record for record in caplog.records if record.getMessage() == announced]
        if announced == "the ledger is consistent":
            assert (line.levelno, line.accounts, line.journal_entries) == (logging.INFO, 0, 0)
        else:
            # Which rule is broken and by how many records — never the records themselves.
            assert (line.levelno, line.broken) == (
                logging.ERROR,
                [{"check": "balance_projection", "violations": 1}],
            )
