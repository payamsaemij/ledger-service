"""A real Kafka broker for the tests that need one.

The suites run without one: the tests that exercise the Kafka adapters skip,
with a clear reason, when no broker is reachable at ``KAFKA_BOOTSTRAP_SERVERS``.
They never touch the platform's real topics or consumer groups — a test gets
a topic of its own and groups of its own — so a test can neither take
partitions from a running service nor put test events on a topic a running
service reads.
"""

import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from kafka.admin import KafkaAdminClient, NewTopic


def bootstrap_servers() -> str:
    return os.environ.get("KAFKA_BOOTSTRAP_SERVERS") or "127.0.0.1:9092"


def broker_is_reachable(bootstrap: str) -> bool:
    try:
        admin = KafkaAdminClient(bootstrap_servers=bootstrap, request_timeout_ms=5000)
    except Exception:  # noqa: BLE001 - any failure means "no broker for this run"
        return False
    try:
        admin.list_topics()
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        admin.close()


@contextmanager
def own_topic(bootstrap: str, prefix: str = "ledger.test.") -> Iterator[str]:
    """A topic that exists for this test only: created here, deleted on exit.

    Returns once the topic's partition has a leader, so the first produce
    does not race the broker's election.
    """
    admin = KafkaAdminClient(bootstrap_servers=bootstrap, request_timeout_ms=10_000)
    name = f"{prefix}{uuid.uuid4().hex[:10]}"
    admin.create_topics([NewTopic(name=name, num_partitions=1, replication_factor=1)])
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            (description,) = admin.describe_topics([name])
            if description["partitions"] and all(p["leader"] >= 0 for p in description["partitions"]):
                break
            time.sleep(0.2)
        yield name
    finally:
        try:
            admin.delete_topics([name])
        finally:
            admin.close()


def own_group(prefix: str) -> str:
    """A consumer group that exists for this test only."""
    return f"{prefix}.test-{uuid.uuid4().hex[:8]}"
