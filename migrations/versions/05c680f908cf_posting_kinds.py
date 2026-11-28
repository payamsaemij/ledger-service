"""posting kinds

A journal entry now says which of the bank's operations it books
(Issue 13): a transfer, an external transfer through a rail, a loan
disbursement or a loan repayment. The kind is kept on the entry — the one
place it can never be lost, since entries are never rewritten — so history
needs no backfill for what the ledger posts from now on. A reversal or an
adjustment carries the kind of the entry it corrects; entries posted for no
operation in particular, including every entry before this revision, keep
NULL.

Revision ID: 05c680f908cf
Revises: 210fa8b951e9
Create Date: 2026-11-29 00:00:19

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "05c680f908cf"
down_revision: str | Sequence[str] | None = "210fa8b951e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND_VALUES = "('TRANSFER', 'EXTERNAL_TRANSFER', 'LOAN_DISBURSEMENT', 'LOAN_REPAYMENT')"


def upgrade() -> None:
    op.add_column(
        "journal_entries",
        sa.Column("kind", sa.String(length=24), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_journal_entries_kind_values"),
        "journal_entries",
        f"kind IS NULL OR kind IN {_KIND_VALUES}",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_journal_entries_kind_values"), "journal_entries", type_="check")
    op.drop_column("journal_entries", "kind")
