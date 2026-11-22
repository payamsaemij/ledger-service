"""ORM models of the journal: the posted entries and their lines."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.infrastructure.db.models.base import Base


class JournalEntryModel(Base):
    """A posted journal entry: immutable accounting evidence.

    One entry per operation id (``operation_id`` is unique). Entry-level
    balancing is enforced by the domain and, as a second line of defence, by
    the deferred ``journal_lines_balanced`` constraint trigger (see the
    schema migration): a transaction whose lines do not balance cannot commit.
    """

    __tablename__ = "journal_entries"
    __table_args__ = (UniqueConstraint("operation_id"), Index("ix_journal_entries_posted_at", "posted_at"))

    entry_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(128))
    currency: Mapped[str] = mapped_column(CHAR(3))
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # A reversing entry points at the entry it reverses; the original is
    # never touched (Issue 11).
    reverses_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("journal_entries.entry_id", ondelete="RESTRICT")
    )
    lines: Mapped[list[JournalLineModel]] = relationship(
        order_by="JournalLineModel.line_no", lazy="selectin"
    )


class JournalLineModel(Base):
    """One leg of an entry: which account, which side, how much (positive)."""

    __tablename__ = "journal_lines"
    __table_args__ = (
        CheckConstraint("direction IN ('DEBIT', 'CREDIT')", name="direction_values"),
        CheckConstraint("amount > 0", name="amount_positive"),
        UniqueConstraint("entry_id", "line_no", name="uq_journal_lines_entry_position"),
        # The statement query of Issue 9: a page of an account's lines.
        Index("ix_journal_lines_account", "account_reference", "entry_id"),
    )

    line_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    entry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("journal_entries.entry_id", ondelete="RESTRICT")
    )
    line_no: Mapped[int] = mapped_column(SmallInteger)
    # A line may only ever touch an account the ledger has provisioned.
    account_reference: Mapped[str] = mapped_column(
        ForeignKey("ledger_accounts.reference", ondelete="RESTRICT")
    )
    direction: Mapped[str] = mapped_column(String(6))
    amount: Mapped[int] = mapped_column(BigInteger)
