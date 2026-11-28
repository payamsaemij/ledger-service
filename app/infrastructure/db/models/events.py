"""ORM models of the event tables: the ledger's outbox, its inbox, and events waiting.

``outbox_events``: one row per event the ledger announces, committed in
the SAME transaction as the change it describes. ``event_id`` is the wire
envelope's ``event_id`` — minted at write time, so it is stable across
publish retries (at-least-once delivery). ``position`` is the order the
events were written in: the database numbers the rows itself, because
every row of one transaction carries the same ``created_at``.

``processed_events``: the inbox. The primary key is the envelope's
``event_id``; the consumer inserts the row in the same transaction as its
effect, so a redelivered event is a no-op. Insert-only.

``deferred_account_events``: status events that arrived before the ledger
had the account they talk about. Each is applied — once — when the account
is provisioned. What an event says is insert-only; applying only stamps it.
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
