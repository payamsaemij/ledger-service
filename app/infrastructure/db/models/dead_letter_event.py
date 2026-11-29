"""``dead_letter_events``: the messages the consumer gave up on, kept whole.

A dead letter is kept in a transaction of its own, before the offset of its
message is committed: a message is either applied, or it is here. What
arrived and why it failed are written once, and nothing is ever deleted.
Only a replay changes a row — it counts the attempt, stamps when, and says
once the event was applied — and a row replayed to success changes no more.

A message is recognised by the envelope's ``event_id`` when it carried a
usable one, and by where it came from always: delivered again, it is kept
once.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.application.ledger.events.ports import Failure
from app.infrastructure.db.models.base import Base

#: Every reason the ledger can give up on a message, taken from the
#: application's own list so the constraint cannot fall behind it (the
#: migration keeps a frozen copy, as a migration must).
FAILURE_VALUES = ", ".join(f"'{failure.value}'" for failure in Failure)


class DeadLetterEventModel(Base):
    """A message the consumer gave up on, as it arrived and with why it ended here."""

    __tablename__ = "dead_letter_events"
    __table_args__ = (
        CheckConstraint(f"failure IN ({FAILURE_VALUES})", name="failure_values"),
        CheckConstraint("attempts > 0", name="attempts_positive"),
        CheckConstraint("replay_attempts >= 0", name="replay_attempts_non_negative"),
        CheckConstraint(
            "replay_attempts = 0 OR last_replay_at IS NOT NULL", name="replayed_only_after_a_replay"
        ),
        CheckConstraint(
            "last_replay_at IS NULL OR replay_attempts > 0", name="stamped_only_with_a_replay"
        ),
        CheckConstraint("replayed_at IS NULL OR replay_attempts > 0", name="resolved_by_a_replay"),
        # The envelope's id, when the message carried a usable one.
        UniqueConstraint("event_id", name="uq_dead_letter_events_event_id"),
        # Where it came from: always known.
        UniqueConstraint(
            "topic", "partition", "topic_offset", name="uq_dead_letter_events_origin"
        ),
        # What the replay looks for: the oldest still waiting.
        Index(
            "ix_dead_letter_events_waiting",
            "failed_at",
            postgresql_where=text("replayed_at IS NULL"),
        ),
    )

    dead_letter_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    event_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    topic: Mapped[str] = mapped_column(String(249))
    partition: Mapped[int] = mapped_column(Integer)
    #: The message's offset on that partition. Not ``offset``: that is
    #: PostgreSQL's own word, and a column may not go by it unquoted.
    topic_offset: Mapped[int] = mapped_column(BigInteger)
    handler_name: Mapped[str] = mapped_column(String(100))
    event_type: Mapped[str | None] = mapped_column(String(64))
    schema_version: Mapped[int | None] = mapped_column(Integer)
    key: Mapped[str | None] = mapped_column(Text)
    value: Mapped[str] = mapped_column(Text)
    failure: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer)
    failed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    replay_attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    last_replay_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    #: Set once, when a replay took the message.
    replayed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
