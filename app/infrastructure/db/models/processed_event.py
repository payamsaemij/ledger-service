"""``processed_events``: the inbox. The primary key is the envelope's
``event_id``; the consumer inserts the row in the same transaction as its
effect, so a redelivered event is a no-op. Insert-only.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, String, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.db.models.base import Base


class ProcessedEventModel(Base):
    """The inbox: one row per event the ledger has processed (its dedupe ledger)."""

    __tablename__ = "processed_events"

    event_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    consumed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    handler_name: Mapped[str] = mapped_column(String(100))
    note: Mapped[str | None] = mapped_column(Text)
