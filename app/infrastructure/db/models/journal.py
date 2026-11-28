"""ORM models of the journal: the posted entries and their lines."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.domain.ledger import PostingKind
from app.infrastructure.db.models.base import Base

#: Every kind of the bank's operations an entry can book, taken from the
#: domain's own list so the constraint cannot fall behind it (the migration
#: keeps a frozen copy, as a migration must). ``kind`` is NULL for an entry
#: that books none of them in particular.
POSTING_KIND_VALUES = ", ".join(f"'{kind.value}'" for kind in PostingKind)


class JournalEntryModel(Base):
    """A posted journal entry: immutable accounting evidence.

    One entry per operation id (``operation_id`` is unique). Entry-level
    balancing is enforced by the domain and, as a second line of defence, by
    the deferred ``journal_lines_balanced`` constraint trigger (see the
    schema migration): a transaction whose lines do not balance cannot commit.

    A correction — a reversal or an adjustment — is a row of this table
    like any other entry. It names the entry it corrects and says why it
    was made and who asked for it; the database refuses one that does not
    (``correction_is_justified``), an entry corrected twice by a reversal
    (``reverses_entry_id`` is unique) and an entry naming itself.
    """

    __tablename__ = "journal_entries"
    __table_args__ = (
        UniqueConstraint("operation_id"),
        # A reversing entry points at the entry it reverses; the original is
        # never touched. Unique: an entry is reversed at most once.
        UniqueConstraint("reverses_entry_id"),
        # The target of the lines' composite foreign key: a line carries its
        # entry's posting time, and this is what ties the two together.
        UniqueConstraint("entry_id", "posted_at", name="uq_journal_entries_entry_id_posted_at"),
        Index("ix_journal_entries_posted_at", "posted_at"),
        CheckConstraint(
            "(reverses_entry_id IS NULL AND adjusts_entry_id IS NULL"
            " AND reason IS NULL AND requested_by IS NULL)"
            " OR (reverses_entry_id IS NOT NULL AND adjusts_entry_id IS NULL"
            " AND reason IS NOT NULL AND btrim(reason) <> ''"
            " AND requested_by IS NOT NULL AND btrim(requested_by) <> '')"
            " OR (adjusts_entry_id IS NOT NULL AND reverses_entry_id IS NULL"
            " AND reason IS NOT NULL AND btrim(reason) <> ''"
            " AND requested_by IS NOT NULL AND btrim(requested_by) <> '')",
            name="correction_is_justified",
        ),
        CheckConstraint(
            "(reverses_entry_id IS NULL OR reverses_entry_id <> entry_id)"
            " AND (adjusts_entry_id IS NULL OR adjusts_entry_id <> entry_id)",
            name="does_not_correct_itself",
        ),
        CheckConstraint(
            f"kind IS NULL OR kind IN ({POSTING_KIND_VALUES})", name="kind_values"
        ),
    )

    entry_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(128))
    currency: Mapped[str] = mapped_column(CHAR(3))
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # A reversing entry points at the entry it reverses; the original is
    # never touched (Issue 11).
    reverses_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("journal_entries.entry_id", ondelete="RESTRICT")
    )
    # An adjusting entry points at the entry it corrects. Both references
    # always point at an entry that exists before the correction does.
    adjusts_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("journal_entries.entry_id", ondelete="RESTRICT")
    )
    # Why a correction was made, and who asked for it (NULL for a plain
    # posting; see ``correction_is_justified``).
    reason: Mapped[str | None] = mapped_column(Text)
    requested_by: Mapped[str | None] = mapped_column(String(128))
    # Which of the bank's operations the entry books (a transfer, a loan
    # disbursement, ...); NULL for a plain posting.
    kind: Mapped[str | None] = mapped_column(String(24))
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
        # The entry must exist AND the copied posting time must equal the
        # entry's own: the statement index below orders by this column, so
        # it may never drift from the truth on the entry.
        ForeignKeyConstraint(
            ["entry_id", "posted_at"],
            ["journal_entries.entry_id", "journal_entries.posted_at"],
            name="fk_journal_lines_journal_entries_entry_id",
            ondelete="RESTRICT",
            # Checked at COMMIT: a posting writes the entry and its lines in
            # one transaction, so the order of the statements cannot matter.
            deferrable=True,
            initially="DEFERRED",
        ),
        # An account's statement (Issue 9): a page is a range of this index,
        # read newest first — its cost grows with how far back the reader
        # pages, not with how many lines the account has.
        Index("ix_journal_lines_statement", "account_reference", "posted_at", "entry_id", "line_no"),
    )

    line_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    entry_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    # The entry's posting time, copied onto the line (enforced equal by the
    # composite foreign key above).
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    line_no: Mapped[int] = mapped_column(SmallInteger)
    # A line may only ever touch an account the ledger has provisioned.
    account_reference: Mapped[str] = mapped_column(
        ForeignKey("ledger_accounts.reference", ondelete="RESTRICT")
    )
    direction: Mapped[str] = mapped_column(String(6))
    amount: Mapped[int] = mapped_column(BigInteger)
