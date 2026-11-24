"""ORM model of the posting operation — the durable idempotency record."""

import uuid
from datetime import datetime

from sqlalchemy import CHAR, CheckConstraint, DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.db.models.base import Base


class PostingOperationModel(Base):
    """What finally happened to one operation id.

    Exactly one outcome per row (posted OR rejected), enforced by a CHECK
    constraint, and never rewritten afterwards: the row is immutable.
    """

    __tablename__ = "posting_operations"
    __table_args__ = (
        CheckConstraint(
            "rejection_reason IN ('INSUFFICIENT_FUNDS', 'ACCOUNT_INELIGIBLE')",
            name="rejection_reason_values",
        ),
        CheckConstraint(
            "(journal_entry_id IS NOT NULL AND rejection_reason IS NULL)"
            " OR (journal_entry_id IS NULL AND rejection_reason IS NOT NULL)",
            name="exactly_one_outcome",
        ),
    )

    operation_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_fingerprint: Mapped[str] = mapped_column(CHAR(64))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    journal_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "journal_entries.entry_id",
            ondelete="RESTRICT",
            # Checked at COMMIT: a posting writes the entry and this record
            # in one transaction, so the order of the statements cannot matter.
            deferrable=True,
            initially="DEFERRED",
        )
    )
    rejection_reason: Mapped[str | None] = mapped_column(String(24))
    rejection_detail: Mapped[str | None] = mapped_column(Text)
