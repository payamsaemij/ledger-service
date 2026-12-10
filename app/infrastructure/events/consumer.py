"""The consumer thread: what stands between a topic and the delivery policy.

A daemon thread that connects to the broker, hands everything its consumer
gives to ``EventDelivery`` one message at a time, and reconnects with
exponential backoff whenever the broker fails. A broker outage therefore
never crashes the process; it only delays the events. What the delivery
does with a message — handle it, retry it, dead-letter it — is
``delivery``'s business, and so is telling the instrumentation how each
delivery ended and how long its handling took. ``connect`` builds the
consumer, and tests inject one that returns a fake.

The thread also measures its own lag — how many messages the topic holds
that its group has not committed past — after a poll, every
``lag_sample_seconds``. It is the only place that can: the Kafka client is
not used from any other thread. ``lag`` is the last measurement, for the
metrics.
"""

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from kafka import KafkaConsumer

from app.application.ledger.events.ports import DeadLetterRecorder
from app.infrastructure.events.delivery import (
    BACKOFF_SECONDS,
    MAX_ATTEMPTS,
    MAX_BACKOFF_SECONDS,
    Consumer,
    EventDelivery,
    Outcome,
)
from app.infrastructure.instrumentation import Instrumentation
from app.infrastructure.tracing import Tracing

logger = logging.getLogger(__name__)

_POLL_IDLE_MILLISECONDS = 1000
_POLL_BATCH = 100

#: How often the thread measures how far behind the end of its topic it is.
LAG_SAMPLE_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class LagSample:
    """How far behind the consumer was, and when that was measured."""

    #: Messages on its partitions that its group has not reached.
    messages: int
    sampled_at: datetime


def behind_the_end(consumer: KafkaConsumer) -> int | None:
    """How many messages the consumer's group has not committed past.

    The end offset of each partition less the offset the group committed:
    the one a restarted consumer resumes from, so the lag is exactly what
    would be delivered again if the service died now. A partition the group
    never committed on counts from its beginning — where this consumer is
    configured to start one (``auto_offset_reset='earliest'``).

    ``None`` while the consumer holds no partition (a group that is still
    joining, or rebalancing): nothing can be said about its lag then, and
    the last measurement stands.
    """
    partitions = consumer.assignment()
    if not partitions:
        return None
    behind = 0
    for partition, end in consumer.end_offsets(partitions).items():
        committed = consumer.committed(partition)
        if committed is None:
            committed = consumer.beginning_offsets([partition])[partition]
        behind += int(end) - int(committed)
    return behind


class EventConsumerThread(threading.Thread):
    """Daemon thread draining one topic into a handler (CONTRACT-C).

    After a failed delivery the rest of the fetched batch is dropped: the
    failed message is the next one the broker gives, so nothing is handled
    ahead of it — and the same consumer goes on giving it; only a failure
    of the consumer itself closes it and reconnects, with exponential
    backoff. A message the delivery gives up on is dead-lettered by it,
    into ``dead_letters``, and the loop moves on to the next.
    """

    def __init__(
        self,
        *,
        bootstrap_servers: str,
        group_id: str,
        topic: str,
        handler: Callable[[Any], None],
        handler_name: str,
        dead_letters: DeadLetterRecorder,
        max_attempts: int = MAX_ATTEMPTS,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 30.0,
        retry_backoff_seconds: float = BACKOFF_SECONDS,
        retry_max_backoff_seconds: float = MAX_BACKOFF_SECONDS,
        lag_sample_seconds: float = LAG_SAMPLE_SECONDS,
        measure_lag: Callable[[Consumer], int | None] | None = None,
        connect: Callable[[], Consumer] | None = None,
        tracing: Tracing | None = None,
        instrumentation: Instrumentation | None = None,
    ) -> None:
        super().__init__(name=f"events-consumer-{group_id}", daemon=True)
        self._bootstrap_servers = bootstrap_servers
        self._group_id = group_id
        self._topic = topic
        self._max_attempts = max_attempts
        self._base_backoff = base_backoff_seconds
        self._max_backoff = max_backoff_seconds
        self._stop_event = threading.Event()
        #: ``None`` when there is nothing to measure with (the tests): then
        #: the lag is never known.
        self._measure_lag = measure_lag
        self._lag_sample_seconds = lag_sample_seconds
        self._lag: LagSample | None = None
        self._next_lag_sample = 0.0  # the monotonic time of the next measurement: at once
        self._delivery = EventDelivery(
            handler,
            handler_name=handler_name,
            dead_letters=dead_letters,
            max_attempts=max_attempts,
            backoff_seconds=retry_backoff_seconds,
            max_backoff_seconds=retry_max_backoff_seconds,
            pause=self._stop_event.wait,
            tracing=tracing,
            instrumentation=instrumentation,
        )
        self._connect = connect or self._kafka_consumer

    @property
    def lag(self) -> LagSample | None:
        """The last measurement of how far behind the topic the consumer is."""
        return self._lag

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        backoff = self._base_backoff
        while not self._stop_event.is_set():
            try:
                consumer = self._connect()
            except Exception as error:  # noqa: BLE001 - an outage must not crash the thread
                logger.warning(
                    "the kafka consumer could not be made; it is tried again",
                    extra={"retry_in_ms": round(backoff * 1000)},
                    exc_info=error,
                )
                if self._stop_event.wait(backoff):
                    return
                backoff = min(backoff * 2, self._max_backoff)
                continue

            backoff = self._base_backoff
            try:
                self._drain(consumer)
            except Exception as error:  # noqa: BLE001 - an outage must not crash the thread
                logger.warning(
                    "the kafka consumer failed; it is made again",
                    extra={"retry_in_ms": round(backoff * 1000)},
                    exc_info=error,
                )
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2, self._max_backoff)
            finally:
                # Offsets were committed after every handled or dead-lettered
                # message; a mid-flight one stays uncommitted and is redelivered.
                try:
                    consumer.close(autocommit=False)
                except Exception:  # noqa: BLE001 - closing must never raise
                    logger.debug("closing the kafka consumer failed", exc_info=True)

    def _drain(self, consumer: Consumer) -> None:
        """Handle what the topic gives until a stop is requested.

        Raises whatever the consumer raises, which is what makes the caller
        close it and reconnect. A failed delivery keeps the same consumer:
        the message was seeked back, so it is the next one this consumer
        gives, and the rest of the fetched batch is left for after it.
        """
        while not self._stop_event.is_set():
            # Manual poll (not the blocking iterator) so an idle topic never
            # forces a reconnect or a group rejoin.
            records = consumer.poll(timeout_ms=_POLL_IDLE_MILLISECONDS, max_records=_POLL_BATCH)
            # After the poll: a consumer that has just joined only then holds
            # its partitions, and nothing of what it fetched is handled yet.
            self._measure_lag_if_due(consumer)
            retrying = False
            for messages in records.values():
                for message in messages:
                    if self._stop_event.is_set():
                        return
                    if self._delivery.deliver(consumer, message) is Outcome.RETRY:
                        retrying = True
                        break
                if retrying:
                    break

    def _measure_lag_if_due(self, consumer: Consumer) -> None:
        """Measure the lag when its time has come; a measurement that fails costs nothing."""
        if self._measure_lag is None:
            return
        now = time.monotonic()
        if now < self._next_lag_sample:
            return
        try:
            behind = self._measure_lag(consumer)
        except Exception as error:  # noqa: BLE001 - knowing the lag must never cost a message
            logger.debug("the consumer's lag could not be measured", exc_info=error)
            # Nothing was learned: wait out the interval before asking again.
            self._next_lag_sample = now + self._lag_sample_seconds
            return
        if behind is None:
            return  # no partition yet: looked for again on the next round
        self._next_lag_sample = now + self._lag_sample_seconds
        self._lag = LagSample(messages=behind, sampled_at=datetime.now(UTC))

    def _kafka_consumer(self) -> Consumer:
        return KafkaConsumer(
            self._topic,
            bootstrap_servers=self._bootstrap_servers,
            group_id=self._group_id,
            enable_auto_commit=False,
            # A fresh group replays what the topic still holds; the inbox
            # makes that safe, and it provisions accounts opened while the
            # ledger was not listening.
            auto_offset_reset="earliest",
            api_version_auto_timeout_ms=2000,
        )
