"""Ending expired holds — the periodic sweep (Issue 10).

The sweep is the service's background task: ``run_reservation_sweep`` is
the loop the application's lifespan starts, and ``ExpireReservationsHandler``
is the one pass it repeats.
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime

from app.application.ledger.expiry import expire_due_holds
from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import AccountReference, Reservation

logger = logging.getLogger(__name__)


class ExpireReservationsHandler:
    """Ends every hold whose time has passed, one account per transaction.

    The periodic sweep of the service. It exists for accounts nothing else
    touches: the write paths end expired holds themselves (see
    ``app.application.ledger.expiry``), so this only keeps reads of a quiet
    account's available balance from staying stale.
    """

    def __init__(self, uow_factory: Callable[[], UnitOfWork]) -> None:
        self._uow_factory = uow_factory

    def handle(self, *, now: datetime | None = None) -> tuple[Reservation, ...]:
        """One pass over every account with due holds; what the pass ended."""
        now = now or datetime.now(UTC)
        with self._uow_factory() as uow:
            references = uow.reservations.accounts_with_due(now=now)
            uow.rollback()

        expired: list[Reservation] = []
        for reference in references:
            try:
                expired.extend(self._expire_on(reference, now))
            except Exception:  # noqa: BLE001 - one bad account must not stop the sweep
                logger.exception(
                    "expiring the holds of account %s failed; continuing the sweep", reference
                )
        return tuple(expired)

    def _expire_on(self, reference: AccountReference, now: datetime) -> tuple[Reservation, ...]:
        with self._uow_factory() as uow:
            locked = uow.accounts.get_locked({reference})
            if reference not in locked:
                return ()
            _, expired = expire_due_holds(uow, locked, now)
            if expired:
                uow.commit()
            else:  # ended by someone else between the listing and the lock
                uow.rollback()
            return expired


async def run_reservation_sweep(
    service: ExpireReservationsHandler, interval_seconds: float
) -> None:
    """The periodic lifespan task: one expiry pass every interval, forever.

    The synchronous pass runs off the event loop (``to_thread``), so request
    handling never waits on it. A failing pass is logged and the next
    interval runs again — the loop itself never dies.

    On shutdown the loop stops, but a pass that is already running is left
    to finish: its thread cannot be interrupted, and it must not go on
    working after the application has disposed its database engine. Each
    account it handles is a transaction of its own, so finishing is safe.
    """
    while True:
        await asyncio.sleep(interval_seconds)
        running = asyncio.ensure_future(asyncio.to_thread(service.handle))
        try:
            expired = await asyncio.shield(running)
        except asyncio.CancelledError:
            # Shutdown while a pass is in flight: wait for it, then stop.
            await asyncio.wait({running})
            if not running.cancelled():
                running.exception()  # retrieved here: it is not this loop's to log
            raise
        except Exception:  # noqa: BLE001 - keep the loop alive no matter what
            logger.exception("reservation sweep cycle failed; retrying next interval")
        else:
            if expired:
                logger.info("reservation sweep: ended %d expired hold(s)", len(expired))
