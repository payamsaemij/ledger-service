"""reversals and adjustments

A mistake in the journal is never fixed by editing or deleting an entry:
it is corrected with a NEW entry that names the one it corrects (Issue
11). A reversal undoes an entry in full; an adjustment corrects part of
one. Both are rows of ``journal_entries``, so they are insert-only like
every other entry, and each says why it was made (``reason``) and who
asked for it (``requested_by``).

This revision gives ``journal_entries`` what a correction needs:

- ``adjusts_entry_id``: the entry an adjustment corrects (a reversal
  already had ``reverses_entry_id``), with a foreign key to that entry;
- ``reason`` and ``requested_by``: NULL for a plain posting, mandatory for
  a correction. ``correction_is_justified`` accepts exactly three shapes
  of entry: a plain posting, a justified reversal, a justified adjustment;
- ``does_not_correct_itself``: an entry may not name itself;
- ``reverses_entry_id`` becomes UNIQUE: an entry is reversed at most once,
  whatever the application does.

Existing entries are plain postings: the three new columns start NULL and
every existing row satisfies the new constraints.

Revision ID: 9857a25bf197
Revises: 2fc299db9a2a
Create Date: 2026-11-24 20:08:22

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9857a25bf197"
down_revision: str | Sequence[str] | None = "2fc299db9a2a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JUSTIFIED = (
    "(reverses_entry_id IS NULL AND adjusts_entry_id IS NULL"
    " AND reason IS NULL AND requested_by IS NULL)"
    " OR (reverses_entry_id IS NOT NULL AND adjusts_entry_id IS NULL"
    " AND reason IS NOT NULL AND btrim(reason) <> ''"
    " AND requested_by IS NOT NULL AND btrim(requested_by) <> '')"
    " OR (adjusts_entry_id IS NOT NULL AND reverses_entry_id IS NULL"
    " AND reason IS NOT NULL AND btrim(reason) <> ''"
    " AND requested_by IS NOT NULL AND btrim(requested_by) <> '')"
)
_NOT_ITSELF = (
    "(reverses_entry_id IS NULL OR reverses_entry_id <> entry_id)"
    " AND (adjusts_entry_id IS NULL OR adjusts_entry_id <> entry_id)"
)


def upgrade() -> None:
    op.add_column("journal_entries", sa.Column("adjusts_entry_id", sa.Uuid(), nullable=True))
    op.add_column("journal_entries", sa.Column("reason", sa.Text(), nullable=True))
    op.add_column(
        "journal_entries", sa.Column("requested_by", sa.String(length=128), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_journal_entries_correction_is_justified"), "journal_entries", _JUSTIFIED
    )
    op.create_check_constraint(
        op.f("ck_journal_entries_does_not_correct_itself"), "journal_entries", _NOT_ITSELF
    )
    op.create_foreign_key(
        op.f("fk_journal_entries_journal_entries_adjusts_entry_id"),
        "journal_entries",
        "journal_entries",
        ["adjusts_entry_id"],
        ["entry_id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        op.f("uq_journal_entries_reverses_entry_id"), "journal_entries", ["reverses_entry_id"]
    )


def downgrade() -> None:
    op.drop_constraint(op.f("uq_journal_entries_reverses_entry_id"), "journal_entries", type_="unique")
    op.drop_constraint(
        op.f("fk_journal_entries_journal_entries_adjusts_entry_id"),
        "journal_entries",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("ck_journal_entries_does_not_correct_itself"), "journal_entries", type_="check"
    )
    op.drop_constraint(
        op.f("ck_journal_entries_correction_is_justified"), "journal_entries", type_="check"
    )
    op.drop_column("journal_entries", "requested_by")
    op.drop_column("journal_entries", "reason")
    op.drop_column("journal_entries", "adjusts_entry_id")
