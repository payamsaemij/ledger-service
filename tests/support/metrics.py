"""Read what ``/metrics`` answers, as the metrics standard lists it.

The same file is in every service: it is how each one is held to the standard
(banking-observability, ``docs/standards/metrics.md``).
"""

import re
from collections.abc import Mapping

#: Every metric of the standard, by the name its samples share once their
#: suffix is taken off (``_total``, ``_created``, ``_bucket``, ``_sum``,
#: ``_count``), and the labels it may carry — and no others.
STANDARD_METRICS: dict[str, frozenset[str]] = {
    "http_requests": frozenset({"method", "route", "status"}),
    "http_request_duration_seconds": frozenset({"method", "route", "status"}),
    "http_requests_in_flight": frozenset(),
    "db_statement_duration_seconds": frozenset({"kind"}),
    "db_errors": frozenset(),
    "db_pool_connections": frozenset({"state"}),
    "kafka_producer_messages": frozenset({"topic", "outcome"}),
    "kafka_producer_send_duration_seconds": frozenset({"topic", "outcome"}),
    "kafka_consumer_deliveries": frozenset({"topic", "outcome"}),
    "kafka_consumer_processing_duration_seconds": frozenset({"topic", "outcome"}),
    "python_gc_objects_collected": frozenset({"generation"}),
    "python_gc_objects_uncollectable": frozenset({"generation"}),
    "python_gc_collections": frozenset({"generation"}),
    "python_info": frozenset({"implementation", "major", "minor", "patchlevel", "version"}),
    "python_event_loop_lag_seconds": frozenset(),
    "process_cpu_seconds": frozenset(),
    "process_resident_memory_bytes": frozenset(),
    "process_virtual_memory_bytes": frozenset(),
    "process_open_fds": frozenset(),
    "process_max_fds": frozenset(),
    "process_start_time_seconds": frozenset(),
}

#: The histograms, whose buckets carry the ``le`` the format gives them.
_HISTOGRAMS = frozenset(
    {
        "http_request_duration_seconds",
        "db_statement_duration_seconds",
        "kafka_producer_send_duration_seconds",
        "kafka_consumer_processing_duration_seconds",
    }
)

#: The Kafka metrics, by the side that exposes them. A service that sends
#: nothing to Kafka has no series of the producer's, and one that reads
#: nothing from it none of the consumer's: it gives those to the rule.
PRODUCER_METRICS = frozenset({"kafka_producer_messages", "kafka_producer_send_duration_seconds"})
CONSUMER_METRICS = frozenset(
    {"kafka_consumer_deliveries", "kafka_consumer_processing_duration_seconds"}
)

_SUFFIXES = ("_bucket", "_count", "_total")
#: What a histogram adds to its readings and what a counter adds to its value:
#: kept for the format, of no use to an assertion.
_LEFT_OUT = ("_created", "_sum")
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def samples(body: str) -> list[tuple[str, dict[str, str], float]]:
    """``(family, labels, value)`` for every sample of an answer.

    The HELP and TYPE lines are left out, and so are the `_created` and `_sum`
    samples of the format, which no assertion here needs. A histogram's buckets
    are samples of the histogram's family, told apart by their ``le``.
    """
    found = []
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        # `name{a="1",b="2"} 3.0`, or `name 3.0` for what carries no labels.
        head, _, value = line.partition(" ")
        name, brace, labels = head.partition("{")
        if name.endswith(_LEFT_OUT):
            continue
        family = name
        for suffix in _SUFFIXES:
            if family.endswith(suffix):
                family = family.removesuffix(suffix)
                break
        found.append((family, dict(_LABEL.findall(labels)) if brace else {}, float(value)))
    return found


def sample(body: str, family: str, **labels: str) -> float | None:
    """The value of the sample of ``family`` with exactly these labels; ``None`` if there is none."""
    for name, found, value in samples(body):
        if name == family and found == dict(labels):
            return value
    return None


def assert_beside_the_standard(
    body: str,
    application: Mapping[str, frozenset[str]] | None = None,
    without: frozenset[str] = frozenset(),
) -> None:
    """Every metric of the standard is in the answer, and none has a label beyond its own.

    ``application`` is what else the service exposes — what the standard lets
    it count of its own work, each metric with the labels it may carry, as the
    service's ``tests/support/application_metrics.py`` lists them. Those are
    held to the same two rules; nothing else may be in the answer.

    ``without`` is the Kafka metrics of a side the service does not have —
    ``PRODUCER_METRICS``, ``CONSUMER_METRICS``, or both — which it has no
    series of. Nothing else may be left out.
    """
    beyond = without - (PRODUCER_METRICS | CONSUMER_METRICS)
    assert not beyond, f"not a Kafka metric to leave out: {sorted(beyond)}"
    expected = {**STANDARD_METRICS, **(application or {})}
    for name in without:
        expected.pop(name, None)
    found: dict[str, set[str]] = {}
    for family, labels, _ in samples(body):
        assert family in expected, f"{family} is not a metric of the standard"
        found.setdefault(family, set()).update(labels)
    missing = sorted(set(expected) - set(found))
    assert not missing, f"not exposed: {missing}"
    for family, labels in found.items():
        allowed = expected[family] | ({"le"} if family in _HISTOGRAMS else set())
        beyond = sorted(labels - allowed)
        assert not beyond, f"{family} carries {beyond}, which the standard does not list"
