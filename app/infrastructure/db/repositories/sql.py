"""SQL expressions the repositories share: how journal lines are read.

Internal to the ``repositories`` package: its modules import them, nothing
else does. Two queries live here because two readers must agree on them
exactly: what an account's balance is as the journal alone says it is, and
what its reserved amount is as its holds alone say it is. The repositories
rebuild the projections from them, and reconciliation compares the
projections with them.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, ColumnElement, and_, case, func, or_, select

from app.domain.ledger.journal.statement import StatementKey
from app.domain.ledger.reservations.reservation import ReservationStatus
from app.infrastructure.db.models.account import LedgerAccountModel
from app.infrastructure.db.models.journal import JournalLineModel
from app.infrastructure.db.models.reservation import ReservationModel


def _signed_amount():
    """What a journal line does to its account, as a signed number.

    The SQL mirror of the domain's ``net_movement``: a line on the account's
    normal side adds its amount, a line on the other side subtracts it.
    Every aggregate over lines goes through this ONE expression, in a query
    that joins the line to its account row.
    """
    return case(
        (
            JournalLineModel.direction == LedgerAccountModel.normal_balance,
            JournalLineModel.amount,
        ),
        else_=-JournalLineModel.amount,
    )


def _net_per_account():
    """Every account that has lines, with what they add up to.

    A subquery: ``(account_reference, net)``. An account without lines is
    absent, and reads as a net of zero.
    """
    return (
        select(
            JournalLineModel.account_reference.label("account_reference"),
            func.sum(_signed_amount()).cast(BigInteger).label("net"),
        )
        .join(
            LedgerAccountModel,
            LedgerAccountModel.reference == JournalLineModel.account_reference,
        )
        .group_by(JournalLineModel.account_reference)
    )


def _held_per_account():
    """Every account with ACTIVE holds, with what they add up to.

    A subquery: ``(account_reference, held)``. An account without ACTIVE
    holds is absent, and reads as holding nothing.
    """
    return (
        select(
            ReservationModel.account_reference.label("account_reference"),
            func.sum(ReservationModel.amount).cast(BigInteger).label("held"),
        )
        .where(ReservationModel.status == ReservationStatus.ACTIVE.value)
        .group_by(ReservationModel.account_reference)
    )


def _older_than(key: StatementKey | None) -> ColumnElement[bool] | None:
    """The lines that come AFTER ``key`` in the statement (strictly older).

    Spelled out per column instead of one row comparison: each form keeps
    the statement index's column order, so reading a page stays a range
    scan of that index. ``None`` means "from the top": no condition at all.
    """
    if key is None:
        return None
    posted_at, entry_id, line_no = key
    return or_(
        JournalLineModel.posted_at < posted_at,
        and_(
            JournalLineModel.posted_at == posted_at,
            or_(
                JournalLineModel.entry_id < entry_id,
                and_(
                    JournalLineModel.entry_id == entry_id,
                    JournalLineModel.line_no < line_no,
                ),
            ),
        ),
    )


def _of_later_entry_than(posted_at: datetime, entry_id: UUID) -> ColumnElement[bool]:
    """The lines of the ENTRIES that come after a given entry.

    A line is left with the balance after its WHOLE entry (an entry's lines
    are applied together, netted), so the movement to subtract from the
    account's current balance is that of later entries only.
    """
    return or_(
        JournalLineModel.posted_at > posted_at,
        and_(
            JournalLineModel.posted_at == posted_at,
            JournalLineModel.entry_id > entry_id,
        ),
    )


def _newest_first(line=JournalLineModel):
    """Statement order over a journal line's own key columns."""
    return (line.posted_at.desc(), line.entry_id.desc(), line.line_no.desc())


def _newest_first_of(source):
    """Statement order over an already-selected set of statement columns."""
    return (source.c.posted_at.desc(), source.c.entry_id.desc(), source.c.line_no.desc())
