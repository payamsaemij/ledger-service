"""Publishing the ledger's events to Kafka: the ``EventBroker`` adapter.

Only kafka-python-ng talks to the broker, and only from this package. The
adapter fails soft: a broker outage raises out of ``publish`` — the
publisher counts a failed attempt and retries the row on a later cycle —
and the process itself never crashes.
"""

import json
import logging
from collections.abc import Mapping

from kafka import KafkaProducer

logger = logging.getLogger(__name__)


class KafkaEventBroker:
    """EventBroker over ``KafkaProducer(acks='all')``, JSON/UTF-8.

    The producer is created lazily on the first publish, so a broker that
    is down at start-up cannot break it; after any failed send the producer
    is discarded and the next publish reconnects.
    """

    def __init__(
        self,
        bootstrap_servers: str,
        *,
        send_timeout_seconds: float = 10.0,
        bootstrap_timeout_seconds: float = 5.0,
    ) -> None:
        self._bootstrap_servers = bootstrap_servers
        self._send_timeout_seconds = send_timeout_seconds
        self._bootstrap_timeout_ms = int(bootstrap_timeout_seconds * 1000)
        self._producer: KafkaProducer | None = None

    def publish(self, topic: str, key: str, envelope: Mapping[str, object]) -> None:
        producer = self._producer_or_create()
        try:
            future = producer.send(
                topic,
                key=key.encode("utf-8"),
                value=json.dumps(dict(envelope)).encode("utf-8"),
            )
            future.get(timeout=self._send_timeout_seconds)
        except Exception:
            # The producer's state is unknowable after a failure: drop it so
            # the next publish reconnects from scratch.
            self.close()
            raise

    def close(self) -> None:
        """Discard the producer; the next publish, if any, reconnects."""
        producer, self._producer = self._producer, None
        if producer is not None:
            try:
                producer.close(timeout=self._bootstrap_timeout_ms / 1000)
            except Exception:  # noqa: BLE001 - closing must never raise
                logger.debug("discarding a broken Kafka producer failed", exc_info=True)

    def _producer_or_create(self):
        if self._producer is None:
            self._producer = KafkaProducer(
                bootstrap_servers=self._bootstrap_servers,
                acks="all",
                max_block_ms=self._bootstrap_timeout_ms,
                api_version_auto_timeout_ms=self._bootstrap_timeout_ms,
            )
        return self._producer
