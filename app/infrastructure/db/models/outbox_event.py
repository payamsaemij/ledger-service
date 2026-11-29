"""``outbox_events``: one row per event the ledger announces, committed in
the SAME transaction as the change it describes. ``event_id`` is the wire
envelope's ``event_id`` — minted at write time, so it is stable across
publish retries (at-least-once delivery). ``position`` is the order the
events were written in: the database numbers the rows itself, because
every row of one transaction carries the same ``created_at``.

``abandoned_at`` marks an event the broker will never take as it is: the
publisher set it aside instead of retrying it forever, and it is not
fetched again until it is re-queued. ``last_error`` says why the last
publish failed.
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
    Text,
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
        CheckConstraint(
            "abandoned_at IS NULL OR published_at IS NULL", name="not_published_and_abandoned"
        ),
        CheckConstraint("abandoned_at IS NULL OR last_error IS NOT NULL", name="abandoned_says_why"),
        # The publisher's polling scan: the oldest waiting rows first. An
        # abandoned row does not wait.
        Index(
            "ix_outbox_events_unpublished",
            "position",
            postgresql_where=text("published_at IS NULL AND abandoned_at IS NULL"),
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
    #: Why the last publish failed; written with every failed attempt.
    last_error: Mapped[str | None] = mapped_column(Text)
    #: When the publisher gave the event up as unpublishable; ``None`` while
    #: it is waiting or once it is published.
    abandoned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
