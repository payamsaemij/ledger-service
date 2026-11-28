"""``outbox_events``: one row per event the ledger announces, committed in
the SAME transaction as the change it describes. ``event_id`` is the wire
envelope's ``event_id`` — minted at write time, so it is stable across
publish retries (at-least-once delivery). ``position`` is the order the
events were written in: the database numbers the rows itself, because
every row of one transaction carries the same ``created_at``.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Identity,
    Index,
    Integer,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.db.models.base import Base


class OutboxEventModel(Base):
    """An event the ledger recorded transactionally; published later, in order."""

    __tablename__ = "outbox_events"
    __table_args__ = (
        CheckConstraint("publish_attempts >= 0", name="attempts_non_negative"),
        # The publisher's polling scan: the oldest unpublished rows first.
        Index(
            "ix_outbox_events_unpublished",
            "position",
            postgresql_where=text("published_at IS NULL"),
        ),
    )

    #: The write order, numbered by the database itself.
    position: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    #: Minted at outbox-write time; becomes the envelope's event_id.
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True)
    event_type: Mapped[str] = mapped_column(String(64))
    aggregate_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    payload: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    publish_attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
