"""index journal lines for account statements

An account's statement is one page of its journal lines, newest first
(Issue 9). To read a page from an index instead of sorting the account's
whole history, each line carries a copy of its entry's posting time:

- ``journal_lines.posted_at`` — added nullable, filled from the entry of
  every existing line, then made NOT NULL (so the migration also works on
  a database that already has journal rows);
- a composite foreign key ``(entry_id, posted_at)`` — the entry must exist
  AND the copied time must equal the entry's own, so the copy can never
  drift from the truth;
- ``ix_journal_lines_statement`` on
  ``(account_reference, posted_at, entry_id, line_no)`` — the statement's
  order; it replaces ``ix_journal_lines_account``, whose first column it
  covers.

Revision ID: 372c96f0cebe
Revises: 70fc67a01809
Create Date: 2026-11-23 21:45:56.779758

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "372c96f0cebe"
down_revision: str | Sequence[str] | None = "70fc67a01809"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ENTRY_FOREIGN_KEY = "fk_journal_lines_journal_entries_entry_id"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_unique_constraint(
        "uq_journal_entries_entry_id_posted_at",
        "journal_entries",
        ["entry_id", "posted_at"],
    )
    # 1. Add the column without a NOT NULL requirement — existing rows have
    #    no value for it yet.
    op.add_column(
        "journal_lines",
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=True),
    )
    # 2. Fill it from each line's entry. Journal lines are insert-only, and
    #    the immutability trigger refuses ANY update of a posted line — so
    #    it is disabled for exactly this backfill and enabled again right
    #    after (inside the migration's transaction). Nothing else changes:
    #    account, direction and amount are untouched.
    op.execute("ALTER TABLE journal_lines DISABLE TRIGGER trg_journal_lines_immutable")
    try:
        op.execute(
            "UPDATE journal_lines SET posted_at = journal_entries.posted_at"
            " FROM journal_entries WHERE journal_entries.entry_id = journal_lines.entry_id"
        )
    finally:
        op.execute("ALTER TABLE journal_lines ENABLE TRIGGER trg_journal_lines_immutable")
    # 3. Now every line has its time: the column can be required.
    op.alter_column(
        "journal_lines", "posted_at", nullable=False, existing_type=sa.DateTime(timezone=True)
    )
    op.drop_index("ix_journal_lines_account", table_name="journal_lines")
    op.create_index(
        "ix_journal_lines_statement",
        "journal_lines",
        ["account_reference", "posted_at", "entry_id", "line_no"],
        unique=False,
    )
    op.drop_constraint(_ENTRY_FOREIGN_KEY, "journal_lines", type_="foreignkey")
    op.create_foreign_key(
        _ENTRY_FOREIGN_KEY,
        "journal_lines",
        "journal_entries",
        ["entry_id", "posted_at"],
        ["entry_id", "posted_at"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(_ENTRY_FOREIGN_KEY, "journal_lines", type_="foreignkey")
    op.create_foreign_key(
        _ENTRY_FOREIGN_KEY,
        "journal_lines",
        "journal_entries",
        ["entry_id"],
        ["entry_id"],
        ondelete="RESTRICT",
    )
    op.drop_index("ix_journal_lines_statement", table_name="journal_lines")
    op.create_index(
        "ix_journal_lines_account",
        "journal_lines",
        ["account_reference", "entry_id"],
        unique=False,
    )
    op.drop_column("journal_lines", "posted_at")
    op.drop_constraint(
        "uq_journal_entries_entry_id_posted_at", "journal_entries", type_="unique"
    )
