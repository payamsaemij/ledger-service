"""The periodic lifespan task: one pass every interval, forever.

Both background passes of the service run through this loop — ending
expired holds and publishing the outbox — so its two delicate properties
are written, and tested, once:

- A failing pass is logged and the next interval runs again: the loop
  itself never dies. The first failure of a run is logged with its
  traceback — it may be a bug, and that is where a bug shows — and while the
  same thing goes on failing (a database that is away, a broker that is
  down) each cycle writes one line, so the log stays readable.
- On shutdown the loop stops, but a pass that is already running is left
  to finish. Its thread cannot be interrupted, and it must not go on
  working after the application has disposed its database engine; every
  unit of work a pass opens is a transaction of its own, so finishing is
  safe.

The pass is synchronous and runs off the event loop (``to_thread``), so
request handling never waits on it. The first pass runs after one
interval, never at start-up.
"""

import asyncio
import logging
from collections.abc import Callable


async def run_periodic[T](
    pass_: Callable[[], T],
    interval_seconds: float,
    *,
    logger: logging.Logger,
    name: str,
    after: Callable[[T], None] | None = None,
) -> None:
    """Run ``pass_`` every ``interval_seconds`` until the task is cancelled.

    ``name`` is written as the ``task`` of each line about a failing pass;
    ``after`` sees each result on the event loop, to report it.
    """
    failing_with: type[Exception] | None = None
    while True:
        await asyncio.sleep(interval_seconds)
        running = asyncio.ensure_future(asyncio.to_thread(pass_))
        try:
            result = await asyncio.shield(running)
        except asyncio.CancelledError:
            # Shutdown while a pass is in flight: wait for it, then stop.
            await asyncio.wait({running})
            if not running.cancelled():
                running.exception()  # not a log call: it is retrieved here, not this loop's to log
            raise
        except Exception as error:  # noqa: BLE001 - keep the loop alive no matter what
            if error.__class__ is not failing_with:
                logger.exception(
                    "a periodic pass failed; it is tried again next interval", extra={"task": name}
                )
                failing_with = error.__class__
            else:
                logger.warning(
                    "a periodic pass is still failing; it is tried again next interval",
                    extra={"task": name},
                    exc_info=error,
                )
        else:
            failing_with = None
            if after is not None:
                after(result)
