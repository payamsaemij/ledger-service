"""account lifecycle statuses

A ledger account's status is its bank account's status at Account Service
— PENDING_ACTIVATION, ACTIVE, FROZEN, BLOCKED, CLOSED — carried over by
the lifecycle events (Issue 12), plus CLOSING, which is the ledger's own:
Account Service has closed the bank account while funds are still here.

- ``status`` widens from VARCHAR(16) to VARCHAR(24): ``PENDING_ACTIVATION``
  has 18 characters. Its CHECK lists the six statuses.
- ``SUSPENDED`` becomes ``BLOCKED``. Before this revision the ledger could
  not tell a frozen account from a blocked one; a frozen one still takes
  money in, so it needs a status of its own.
- ``status_changed_at`` records when Account Service last set the status,
  so an event redelivered out of order can be recognised as old.
- ``bank_account_id`` becomes unique where it is set: a bank account has
  at most one ledger account.

Revision ID: 6ee4ed96d82d
Revises: 9857a25bf197
Create Date: 2026-11-28 22:09:06

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "6ee4ed96d82d"
down_revision: str | Sequence[str] | None = "9857a25bf197"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUSES = "status IN ('PENDING_ACTIVATION', 'ACTIVE', 'FROZEN', 'BLOCKED', 'CLOSED', 'CLOSING')"
_FORMER_STATUSES = "status IN ('ACTIVE', 'SUSPENDED', 'CLOSED')"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_ledger_accounts_status_values"), "ledger_accounts", type_="check")
    # SUSPENDED meant "takes nothing", which is what BLOCKED means now.
    op.execute("UPDATE ledger_accounts SET status = 'BLOCKED' WHERE status = 'SUSPENDED'")
    op.alter_column(
        "ledger_accounts",
        "status",
        existing_type=sa.String(length=16),
        type_=sa.String(length=24),
        existing_nullable=False,
    )
    op.create_check_constraint(
        op.f("ck_ledger_accounts_status_values"), "ledger_accounts", _STATUSES
    )
    op.add_column(
        "ledger_accounts",
        sa.Column("status_changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    # The ledger's own accounts, and accounts no event provisioned, carry no
    # bank-account id: the index only covers the ones that do.
    op.create_index(
        "uq_ledger_accounts_bank_account_id",
        "ledger_accounts",
        ["bank_account_id"],
        unique=True,
        postgresql_where=sa.text("bank_account_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_ledger_accounts_bank_account_id", table_name="ledger_accounts")
    op.drop_column("ledger_accounts", "status_changed_at")
    op.drop_constraint(op.f("ck_ledger_accounts_status_values"), "ledger_accounts", type_="check")
    # The former schema has one status for everything that takes nothing.
    op.execute(
        "UPDATE ledger_accounts SET status = 'SUSPENDED'"
        " WHERE status NOT IN ('ACTIVE', 'CLOSED')"
    )
    op.alter_column(
        "ledger_accounts",
        "status",
        existing_type=sa.String(length=24),
        type_=sa.String(length=16),
        existing_nullable=False,
    )
    op.create_check_constraint(
        op.f("ck_ledger_accounts_status_values"), "ledger_accounts", _FORMER_STATUSES
    )
