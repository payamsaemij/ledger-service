"""The periodic lifespan task: one pass every interval, forever.

Both background passes of the service run through this loop — ending
expired holds and publishing the outbox — so its two delicate properties
are written, and tested, once:

- A failing pass is logged and the next interval runs again: the loop
  itself never dies.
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

    ``name`` says which pass failed in the log; ``after`` sees each result
    on the event loop, to report it.
    """
    while True:
        await asyncio.sleep(interval_seconds)
        running = asyncio.ensure_future(asyncio.to_thread(pass_))
        try:
            result = await asyncio.shield(running)
        except asyncio.CancelledError:
            # Shutdown while a pass is in flight: wait for it, then stop.
            await asyncio.wait({running})
            if not running.cancelled():
                running.exception()  # retrieved here: it is not this loop's to log
            raise
        except Exception:  # noqa: BLE001 - keep the loop alive no matter what
            logger.exception("%s failed; retrying next interval", name)
        else:
            if after is not None:
                after(result)
