"""``deferred_account_events``: status events that arrived before the ledger
had the account they talk about. Each is applied — once — when the account
is provisioned. What an event says is insert-only; applying only stamps it.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Text, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.db.models.base import Base


class DeferredAccountEventModel(Base):
    """A status event waiting for the ledger account of the account it names."""

    __tablename__ = "deferred_account_events"
    __table_args__ = (
        # Applied by the database's own clock, never before it was taken in.
        CheckConstraint(
            "applied_at IS NULL OR applied_at >= received_at", name="applied_after_receipt"
        ),
        CheckConstraint("note IS NULL OR applied_at IS NOT NULL", name="noted_when_applied"),
        # What the account's provisioning looks for: its waiting events, in order.
        Index(
            "ix_deferred_account_events_waiting",
            "account_id",
            "occurred_at",
            postgresql_where=text("applied_at IS NULL"),
        ),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    #: The Account Service bank-account id the event names.
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)
