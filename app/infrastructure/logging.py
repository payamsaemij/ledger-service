"""Where the service's own log lines go, and what they look like.

The service logs to the standard streams, which is where the platform's
containers collect logs. Uvicorn configures its own loggers (the server's
start-up lines); everything the service itself logs goes to the root
logger, and the root logger has no handler until :func:`configure_logging`
gives it one — so a service that logs at ``INFO`` is heard at ``INFO``.

Plain text, one line per record, in the shape uvicorn gives its own.
Structured (JSON) logging waits for the platform's log collector, which is
planned infrastructure and not deployed.

One family of loggers is throttled. The Kafka client reports every attempt
to reach its broker in several lines — a connection refused is two errors
and a warning, a few times a second — and nothing of ours would be readable
behind it while a broker is away. Its first line always goes through (it
says why), then at most one every few seconds.
"""

import logging
import time
from collections.abc import Callable

#: Seconds between two lines of the Kafka client.
KAFKA_LINES_EVERY_SECONDS = 5.0


class Throttled(logging.Filter):
    """Passes every record, except that loggers named ``prefix``… get one line every ``seconds``.

    The first line always goes through; a line refused is not kept for later.
    """

    def __init__(
        self, prefix: str, seconds: float, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        super().__init__()
        self._prefix = prefix
        self._seconds = seconds
        self._clock = clock
        self._last: float | None = None

    def filter(self, record: logging.LogRecord) -> bool:
        if not record.name.startswith(self._prefix):
            return True
        now = self._clock()
        if self._last is not None and now - self._last < self._seconds:
            return False
        self._last = now
        return True


def the_log_handler(*, clock: Callable[[], float] = time.monotonic) -> logging.Handler:
    """The service's lines to its stream: level, name, message — and no flood from the Kafka client."""
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s: %(name)s: %(message)s"))
    handler.addFilter(Throttled("kafka", KAFKA_LINES_EVERY_SECONDS, clock=clock))
    return handler


def configure_logging() -> None:
    """Hear the service's own ``INFO`` lines, in the shape uvicorn gives its own.

    Called once, as the application object is built. It changes nothing
    where the root logger is configured already: a test runner collecting
    logs, or a host with logging of its own.
    """
    logging.basicConfig(level=logging.INFO, handlers=[the_log_handler()])
