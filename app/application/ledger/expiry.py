"""Ending expired holds — the one pass every write path runs on its accounts.

A hold reserves its funds until a transaction ENDS it: ``expires_at``
passing frees nothing by itself. So every use case that changes what an
account may use — a posting, a new hold, a capture, a release — first runs
this pass on the accounts it has just locked, and a periodic sweep runs it
for every other account. Until some transaction runs the pass, an expired
hold still counts as reserved, which can only ever show LESS available
than there is (never more).

The caller must already hold the row locks of ``accounts`` (``get_locked``):
holds on one account are then changed by one transaction at a time, so the
account's ``reserved`` only ever moves under its lock, together with the
reservation that caused the change.
"""

from datetime import datetime

from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import (
    AccountReference,
    LedgerAccount,
    Money,
    Reservation,
    ReservationStatus,
)

#: The reason carried by every history record of an expiry.
EXPIRY_REASON = "reservation expired"


def expire_due_holds(
    uow: UnitOfWork,
    accounts: dict[AccountReference, LedgerAccount],
    now: datetime,
) -> tuple[dict[AccountReference, LedgerAccount], tuple[Reservation, ...]]:
    """End the expired ACTIVE holds of ``accounts``; give their funds back.

    Returns the accounts in their new state and the reservations that were
    ended. Everything is staged in the caller's transaction: it commits only
    if the caller commits. Accounts without due holds are returned as they
    are and not rewritten.
    """
    updated = dict(accounts)
    expired: list[Reservation] = []
    for reference, account in accounts.items():
        due = uow.reservations.due_on(reference, now=now)
        if not due:
            continue
        for reservation in due:
            ended = reservation.expire(now=now)
            uow.reservations.save(ended)
            uow.reservations.record(
                ended.change_record(
                    from_status=ReservationStatus.ACTIVE, reason=EXPIRY_REASON
                )
            )
            expired.append(ended)
        given_back = Money(sum(reservation.amount.amount for reservation in due), account.currency)
        updated[reference] = account.unreserve(given_back)
        uow.accounts.save(updated[reference])
    return updated, tuple(expired)
