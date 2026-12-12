"""Publishing the ledger's events to Kafka: the ``EventBroker`` adapter.

Only kafka-python-ng talks to the broker, and only from this package. The
adapter fails soft: when the broker could not take an event now, ``publish``
raises and the publisher counts a failed attempt — the row is retried on a
later cycle and the process itself never crashes because the broker is
down. When the event itself cannot be published it says so
(``EventUnpublishableError``), and the publisher sets the row aside.
"""

import json
import logging
import time
from collections.abc import Mapping

from kafka import KafkaProducer
from kafka.errors import MessageSizeTooLargeError

from app.application.ledger.exceptions import EventUnpublishableError
from app.infrastructure.instrumentation import FAILED, SENT, Instrumentation
from app.infrastructure.tracing import Tracing, publishing

logger = logging.getLogger(__name__)

#: What the broker says when the record itself is at fault. It will say the
#: same thing every time, so the event is set aside instead of retried.
#: Everything else it can say is about now — no broker, no leader, not
#: enough replicas, a timeout — and passes as it is: those rows are retried.
_REFUSED_RECORD = (MessageSizeTooLargeError,)


class KafkaEventBroker:
    """EventBroker over ``KafkaProducer(acks='all')``, JSON/UTF-8.

    The producer is created lazily on the first publish, so a broker that
    is down at start-up cannot break it; after any failed send the producer
    is discarded and the next publish reconnects. The envelope is the
    record's value; the trace the event was recorded in is one header of
    the record (``traceparent``) and nothing more.

    Every publish that reaches the broker's door is told to the
    instrumentation as it ends — sent, or failed — with how long it took
    (banking-observability, ``docs/standards/metrics.md``). And each is a
    span of the application's ``tracing`` where the event kept a context —
    under the span that was open when the event was recorded, and with how
    the send ended; the record carries the span's own context, so that the
    span of the consumer that processes it is under it
    (banking-observability, ``docs/standards/traces.md``).
    """

    def __init__(
        self,
        bootstrap_servers: str,
        *,
        send_timeout_seconds: float = 10.0,
        bootstrap_timeout_seconds: float = 5.0,
        instrumentation: Instrumentation | None = None,
        tracing: Tracing | None = None,
    ) -> None:
        self._bootstrap_servers = bootstrap_servers
        self._send_timeout_seconds = send_timeout_seconds
        self._bootstrap_timeout_ms = int(bootstrap_timeout_seconds * 1000)
        self._producer: KafkaProducer | None = None
        #: Told what the broker answered of each send; ``None`` where nothing is told.
        self._instrumentation = instrumentation
        #: Makes a span of each send where its event kept a context; ``None`` where none is made.
        self._tracing = tracing

    def publish(
        self,
        topic: str,
        key: str,
        envelope: Mapping[str, object],
        *,
        trace_parent: str | None = None,
    ) -> None:
        """Send one record; the context its publishing is made in is its ``traceparent`` header."""
        try:
            key_bytes = key.encode("utf-8")
            record = json.dumps(dict(envelope)).encode("utf-8")
        except (TypeError, ValueError) as error:
            # Never a send: nothing was handed to the broker's door.
            raise EventUnpublishableError(f"the event cannot be serialized: {error}") from error
        began = time.perf_counter()
        outcome = FAILED
        try:
            try:
                with publishing(self._tracing, trace_parent, topic) as publish:
                    self._send(topic, key_bytes, record, publish.headers)
                outcome = SENT
            finally:
                # As the send ends and before the producer is discarded below:
                # the time is the broker's, and a send that failed at the
                # door — no producer could be made — is a send that failed.
                if self._instrumentation is not None:
                    self._instrumentation.producer_answered(
                        topic, outcome, time.perf_counter() - began
                    )
        except _REFUSED_RECORD as error:
            self.close()
            raise EventUnpublishableError(f"the broker refused the record: {error}") from error
        except Exception:
            # The producer's state is unknowable after a failure: drop it so
            # the next publish reconnects from scratch.
            self.close()
            raise

    def _send(
        self, topic: str, key: bytes, record: bytes, headers: list[tuple[str, bytes]] | None
    ) -> None:
        """Hand one record to the producer and wait for what the broker says of it."""
        producer = self._producer_or_create()
        future = producer.send(topic, key=key, value=record, headers=headers)
        future.get(timeout=self._send_timeout_seconds)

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
