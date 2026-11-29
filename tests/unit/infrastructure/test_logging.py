"""How the service's log is set up: what is heard, and what is kept from flooding it.

The handler the root logger is given is tested on loggers of the test's
own — the root logger belongs to whoever runs the tests — and the one line
that configures the root is tested for leaving it alone where it is
configured already.
"""

import io
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

from app.infrastructure.logging import (
    KAFKA_LINES_EVERY_SECONDS,
    Throttled,
    configure_logging,
    the_log_handler,
)

APP_LOGGER = "app.infrastructure.logging-test"
KAFKA_LOGGERS = ("kafka.conn", "kafka.client")


@contextmanager
def a_log(*, clock=time.monotonic) -> Iterator[io.StringIO]:
    """The service's handler on loggers of the test's own, writing to a string."""
    handler = the_log_handler(clock=clock)
    sink = io.StringIO()
    handler.stream = sink
    loggers = [logging.getLogger(name) for name in (APP_LOGGER, *KAFKA_LOGGERS)]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    try:
        yield sink
    finally:
        for logger in loggers:
            logger.removeHandler(handler)
        handler.close()


def test_the_services_own_info_lines_are_heard() -> None:
    with a_log() as sink:
        logging.getLogger(APP_LOGGER).info("reconciliation: consistent")
        logging.getLogger(APP_LOGGER).warning("a hold's account is gone")

        assert sink.getvalue().splitlines() == [
            "INFO: app.infrastructure.logging-test: reconciliation: consistent",
            "WARNING: app.infrastructure.logging-test: a hold's account is gone",
        ]


def test_nothing_changes_where_logging_is_configured_already() -> None:
    """Whoever runs the process — a test runner, a host — owns the root logger."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level

    configure_logging()

    assert root.handlers == handlers
    assert root.level == level


def test_fifty_lines_of_a_broker_away_are_one_line_and_ours_is_never_held_back() -> None:
    """The first line of the storm says why; the rest is dropped."""
    with a_log() as sink:
        for number in range(50):
            logging.getLogger("kafka.conn").error("connect attempt %d failed", number)
            logging.getLogger("kafka.client").warning("node down")
        logging.getLogger(APP_LOGGER).error("a reconciliation failed")

        assert sink.getvalue().splitlines() == [
            "ERROR: kafka.conn: connect attempt 0 failed",
            "ERROR: app.infrastructure.logging-test: a reconciliation failed",
        ]


def test_a_broker_that_comes_back_is_heard_of_within_one_window() -> None:
    now, clock = [100.0], (lambda: now[0])
    with a_log(clock=clock) as sink:
        logging.getLogger("kafka.conn").error("connect attempt failed")
        now[0] += KAFKA_LINES_EVERY_SECONDS
        logging.getLogger("kafka.conn").info("connection complete")

        assert sink.getvalue().splitlines() == [
            "ERROR: kafka.conn: connect attempt failed",
            "INFO: kafka.conn: connection complete",
        ]


def test_the_window_belongs_to_the_whole_family_and_to_nothing_else() -> None:
    throttle = Throttled("kafka", KAFKA_LINES_EVERY_SECONDS, clock=lambda: 100.0)
    kafka = logging.LogRecord("kafka.client", logging.WARNING, "k", 1, "node down", None, None)
    ours = logging.LogRecord(APP_LOGGER, logging.ERROR, "a", 1, "matters", None, None)

    assert throttle.filter(kafka) is True
    assert [throttle.filter(kafka), throttle.filter(ours)] == [False, True]
