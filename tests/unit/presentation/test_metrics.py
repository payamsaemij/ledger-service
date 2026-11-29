"""The operational metrics and how they are rendered in the Prometheus text format."""

from datetime import UTC, datetime, timedelta

from app.application.ledger.maintenance.reconcile import (
    BALANCE_PROJECTION,
    CHECKS,
    Finding,
    ReconciliationReport,
)
from app.application.ledger.ports import Backlogs, InTransit, LedgerCounts
from app.infrastructure.events.consumer import LagSample
from app.presentation.metrics import Metric, PoolReadings, operational_metrics, render

STARTED = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
LIVE = PoolReadings(idle=3, checked_out=1)


def _report(**changes) -> ReconciliationReport:
    fields = {
        "started_at": STARTED,
        "took_seconds": 0.25,
        "counts": LedgerCounts(
            accounts=7,
            journal_entries=8,
            journal_lines=21,
            posting_operations={"POSTED": 8, "INSUFFICIENT_FUNDS": 1},
            reservations={"ACTIVE": 1},
            dead_letters_replayed=0,
            outbox_published_after_retry=0,
        ),
        "findings": tuple(Finding(check, 0, ()) for check in CHECKS),
        "backlogs": Backlogs(0, None, 0, {}, None, 0, None),
        "in_transit": InTransit(0, 0),
    }
    return ReconciliationReport(**{**fields, **changes})


def _metrics(report=None, **changes) -> dict[str, Metric]:
    options = {"failed_runs": 0, "lag": None, "pool": LIVE}
    return {m.name: m for m in operational_metrics(report, **{**options, **changes})}


def _series(metric: Metric) -> dict[tuple, float]:
    return {tuple(sorted(labels.items())): value for labels, value in metric.samples}


def test_before_a_reconciliation_has_run_only_what_needs_no_report_is_exported() -> None:
    assert set(_metrics(report=None)) == {
        "ledger_reconciliation_failed_runs_total",
        "ledger_db_pool_connections",
    }


def test_every_rule_is_exported_with_how_many_records_break_it() -> None:
    broken = tuple(
        Finding(check, 2, ("a", "b")) if check == BALANCE_PROJECTION else Finding(check, 0, ())
        for check in CHECKS
    )

    violations = _metrics(_report(findings=broken))["ledger_reconciliation_violations"]

    assert violations.type == "gauge"
    assert _series(violations) == {
        (("check", check),): 2 if check == BALANCE_PROJECTION else 0 for check in CHECKS
    }


def test_the_report_is_stamped_with_when_it_ran_and_how_long_it_took() -> None:
    metrics = _metrics(_report())

    assert _series(metrics["ledger_reconciliation_last_run_timestamp_seconds"]) == {
        (): STARTED.timestamp()
    }
    assert _series(metrics["ledger_reconciliation_last_run_duration_seconds"]) == {(): 0.25}


def test_posting_outcomes_are_three_series_whether_or_not_any_was_refused() -> None:
    """An absent series must never be mistaken for zero."""
    counts = LedgerCounts(1, 1, 2, {"POSTED": 4}, {}, 0, 0)

    outcomes = _metrics(_report(counts=counts))["ledger_posting_operations_total"]

    assert outcomes.type == "counter"
    assert _series(outcomes) == {
        (("outcome", "POSTED"),): 4,
        (("outcome", "INSUFFICIENT_FUNDS"),): 0,
        (("outcome", "ACCOUNT_INELIGIBLE"),): 0,
    }


def test_how_much_the_ledger_holds_is_exported() -> None:
    metrics = _metrics(_report())

    assert _series(metrics["ledger_accounts"]) == {(): 7}
    assert _series(metrics["ledger_journal_entries"]) == {(): 8}


def test_what_waits_is_exported_with_how_long_the_oldest_has_waited() -> None:
    """Ages are counted up to the moment of the report, not of the scrape."""
    an_hour_earlier = STARTED - timedelta(hours=1)
    backlogs = Backlogs(
        outbox_pending=3,
        outbox_pending_since=an_hour_earlier,
        outbox_abandoned=1,
        dead_letters_waiting={"UNPROCESSABLE": 2},
        dead_letters_waiting_since=STARTED,
        deferred_waiting=4,
        deferred_waiting_since=None,
    )

    metrics = _metrics(_report(backlogs=backlogs))

    assert _series(metrics["ledger_outbox_events_pending"]) == {(): 3}
    assert _series(metrics["ledger_outbox_events_pending_for_seconds"]) == {(): 3600}
    assert _series(metrics["ledger_outbox_events_abandoned"]) == {(): 1}
    assert _series(metrics["ledger_dead_letters_waiting"]) == {
        (("failure", "UNPROCESSABLE"),): 2,
        (("failure", "RETRIES_EXHAUSTED"),): 0,
    }
    assert _series(metrics["ledger_dead_letters_waiting_for_seconds"]) == {(): 0}
    assert _series(metrics["ledger_deferred_account_events_waiting"]) == {(): 4}
    assert _series(metrics["ledger_deferred_account_events_waiting_for_seconds"]) == {(): 0}


def test_what_came_back_is_exported_as_counters() -> None:
    counts = LedgerCounts(1, 1, 2, {}, {}, dead_letters_replayed=5, outbox_published_after_retry=2)

    metrics = _metrics(_report(counts=counts))

    assert _series(metrics["ledger_dead_letters_replayed_total"]) == {(): 5}
    assert _series(metrics["ledger_outbox_events_published_after_retry_total"]) == {(): 2}


def test_money_in_transit_is_exported() -> None:
    metrics = _metrics(_report(in_transit=InTransit(balance=2_000, transfers=4)))

    assert _series(metrics["ledger_in_transit_balance"]) == {(): 2000}
    assert _series(metrics["ledger_external_transfers_posted"]) == {(): 4}


def test_runs_that_failed_are_counted() -> None:
    assert _series(_metrics(failed_runs=3)["ledger_reconciliation_failed_runs_total"]) == {(): 3}


def test_the_consumer_lag_is_exported_only_once_it_was_measured() -> None:
    assert not any(name.startswith("ledger_kafka_consumer") for name in _metrics(lag=None))

    measured = _metrics(lag=LagSample(messages=150, sampled_at=STARTED))

    assert _series(measured["ledger_kafka_consumer_lag"]) == {(): 150}
    assert _series(measured["ledger_kafka_consumer_lag_timestamp_seconds"]) == {
        (): STARTED.timestamp()
    }


def test_the_database_pool_is_exported_by_whether_a_request_holds_a_connection() -> None:
    pool = _metrics(pool=PoolReadings(idle=3, checked_out=2))["ledger_db_pool_connections"]

    assert _series(pool) == {(("state", "checked_out"),): 2, (("state", "idle"),): 3}


class TestTheTextFormat:
    def test_a_metric_is_rendered_with_its_help_its_type_and_its_series(self) -> None:
        metric = Metric(
            "ledger_posting_operations_total",
            "Posting operations recorded. Never decreases.",
            "counter",
            (({"outcome": "INSUFFICIENT_FUNDS"}, 1), ({"outcome": "POSTED"}, 8)),
        )

        assert render([metric]) == (
            "# HELP ledger_posting_operations_total Posting operations recorded. Never decreases.\n"
            "# TYPE ledger_posting_operations_total counter\n"
            'ledger_posting_operations_total{outcome="INSUFFICIENT_FUNDS"} 1\n'
            'ledger_posting_operations_total{outcome="POSTED"} 8\n'
        )

    def test_a_series_without_labels_has_no_braces_and_numbers_keep_their_kind(self) -> None:
        metrics = [
            Metric("ledger_accounts", "Accounts.", "gauge", (({}, 7),)),
            Metric("ledger_took", "Took.", "gauge", (({}, 0.5),)),
        ]

        assert render(metrics) == (
            "# HELP ledger_accounts Accounts.\n"
            "# TYPE ledger_accounts gauge\n"
            "ledger_accounts 7\n"
            "# HELP ledger_took Took.\n"
            "# TYPE ledger_took gauge\n"
            "ledger_took 0.5\n"
        )

    def test_series_are_sorted_by_their_labels_however_they_were_given(self) -> None:
        metric = Metric("m", "help", "gauge", (({"b": "2", "a": "1"}, 1), ({"a": "0"}, 0)))

        assert render([metric]).splitlines()[2:] == ['m{a="0"} 0', 'm{a="1",b="2"} 1']

    def test_help_texts_and_label_values_are_escaped(self) -> None:
        help_text = 'One \\ backslash, one newline\n and a quote ".'
        label_value = 'a\\b"c'
        metric = Metric("m", help_text, "gauge", (({"label": label_value}, 1),))

        lines = render([metric]).splitlines()

        assert lines[0] == r'# HELP m One \\ backslash, one newline\n and a quote ".'
        assert lines[2] == r'm{label="a\\b\"c"} 1'
