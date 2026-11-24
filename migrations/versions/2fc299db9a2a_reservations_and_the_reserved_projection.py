"""reservations and the reserved projection

A reservation (hold) keeps part of an account's balance out of reach
without moving it (Issue 10). Two tables:

- ``reservations``: the holds. One row per hold; ``operation_id`` is
  unique, so a retried request never holds the funds twice. The hold's
  terms (account, amount, expiry, creating operation) are insert-only and
  an ended reservation can never change again — both enforced by trigger.
- ``reservation_status_history``: the audit trail. One insert-only row per
  change (placement, capture, release, expiry), written in the same
  transaction as the change.

Every foreign key that a transaction satisfies with rows it creates
itself (lines and operation records to their entry; history to its
reservation; a capture to its entry) becomes DEFERRABLE: it is checked at
COMMIT, so the order of the statements inside the transaction cannot
decide whether it succeeds.

The account gains ``reserved``, the projection of its ACTIVE holds, and
its floor constraint widens accordingly: what a posting leaves AVAILABLE
(``balance - reserved``) must stay above ``min_balance``. Existing rows
hold nothing, so ``reserved`` starts at 0 and every existing account still
satisfies the widened constraint.

Revision ID: 2fc299db9a2a
Revises: 372c96f0cebe
Create Date: 2026-11-24 10:20:41.518317

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "2fc299db9a2a"
down_revision: str | Sequence[str] | None = "372c96f0cebe"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUS_VALUES = "'ACTIVE', 'CAPTURED', 'RELEASED', 'EXPIRED'"


def upgrade() -> None:
    """Upgrade schema."""
    _widen_the_floor_constraint()
    op.create_table(
        "reservations",
        sa.Column(
            "reservation_id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("account_reference", sa.String(length=64), nullable=False),
        sa.Column("operation_id", sa.String(length=128), nullable=False),
        sa.Column("request_fingerprint", sa.CHAR(length=64), nullable=False),
        sa.Column("currency", sa.CHAR(length=3), server_default="IRR", nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("captured_amount", sa.BigInteger(), nullable=True),
        sa.Column("journal_entry_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("reference", sa.String(length=128), nullable=True),
        sa.CheckConstraint("amount > 0", name=op.f("ck_reservations_amount_positive")),
        sa.CheckConstraint(
            f"status IN ({_STATUS_VALUES})", name=op.f("ck_reservations_status_values")
        ),
        sa.CheckConstraint(
            "expires_at > created_at", name=op.f("ck_reservations_expires_after_creation")
        ),
        sa.CheckConstraint(
            "(status = 'ACTIVE' AND ended_at IS NULL)"
            " OR (status <> 'ACTIVE' AND ended_at IS NOT NULL)",
            name=op.f("ck_reservations_ended_iff_not_active"),
        ),
        sa.CheckConstraint(
            "(status = 'CAPTURED' AND captured_amount IS NOT NULL AND captured_amount > 0"
            " AND captured_amount <= amount AND journal_entry_id IS NOT NULL"
            " AND ended_at IS NOT NULL)"
            " OR (status <> 'CAPTURED' AND captured_amount IS NULL"
            " AND journal_entry_id IS NULL)",
            name=op.f("ck_reservations_outcome_matches_status"),
        ),
        sa.ForeignKeyConstraint(
            ["account_reference"],
            ["ledger_accounts.reference"],
            name=op.f("fk_reservations_ledger_accounts_account_reference"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["journal_entry_id"],
            ["journal_entries.entry_id"],
            name=op.f("fk_reservations_journal_entries_journal_entry_id"),
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.PrimaryKeyConstraint("reservation_id", name=op.f("pk_reservations")),
        sa.UniqueConstraint("operation_id", name=op.f("uq_reservations_operation_id")),
    )
    op.create_index(
        "ix_reservations_active",
        "reservations",
        ["account_reference"],
        unique=False,
        postgresql_where=sa.text("status = 'ACTIVE'"),
    )
    op.create_index(
        "ix_reservations_due",
        "reservations",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("status = 'ACTIVE'"),
    )
    op.create_table(
        "reservation_status_history",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("reservation_id", sa.Uuid(), nullable=False),
        sa.Column("account_reference", sa.String(length=64), nullable=False),
        sa.Column("from_status", sa.String(length=16), nullable=True),
        sa.Column("to_status", sa.String(length=16), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "amount > 0", name=op.f("ck_reservation_status_history_amount_positive")
        ),
        sa.CheckConstraint(
            f"from_status IS NULL OR from_status IN ({_STATUS_VALUES})",
            name=op.f("ck_reservation_status_history_from_status_values"),
        ),
        sa.CheckConstraint(
            f"to_status IN ({_STATUS_VALUES})",
            name=op.f("ck_reservation_status_history_to_status_values"),
        ),
        # ``from_status IS NOT NULL`` matters: a bare comparison with NULL is
        # UNKNOWN, and a CHECK lets UNKNOWN through.
        sa.CheckConstraint(
            "(from_status IS NULL AND to_status = 'ACTIVE')"
            " OR (from_status IS NOT NULL AND from_status = 'ACTIVE'"
            " AND to_status <> 'ACTIVE')",
            name=op.f("ck_reservation_status_history_legal_transition"),
        ),
        sa.ForeignKeyConstraint(
            ["reservation_id"],
            ["reservations.reservation_id"],
            name=op.f("fk_reservation_status_history_reservations_reservation_id"),
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.ForeignKeyConstraint(
            ["account_reference"],
            ["ledger_accounts.reference"],
            name=op.f("fk_reservation_status_history_ledger_accounts_account_reference"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reservation_status_history")),
    )
    op.create_index(
        "ix_reservation_status_history_reservation",
        "reservation_status_history",
        ["reservation_id", "changed_at"],
        unique=False,
    )
    _defer_foreign_keys_checked_against_the_transactions_own_rows()
    _create_guards()
    _apply_role_grants()


def _widen_the_floor_constraint() -> None:
    """Give accounts ``reserved`` and guard what they leave AVAILABLE."""
    op.add_column(
        "ledger_accounts",
        sa.Column("reserved", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
    )
    op.drop_constraint(
        op.f("ck_ledger_accounts_balance_above_floor"), "ledger_accounts", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_ledger_accounts_reserved_non_negative"), "ledger_accounts", "reserved >= 0"
    )
    # Before this revision the floor guarded the balance itself; no row held
    # anything, so "balance - reserved" equals the balance for all of them.
    op.create_check_constraint(
        op.f("ck_ledger_accounts_balance_above_floor"),
        "ledger_accounts",
        "balance - reserved >= min_balance",
    )


def _defer_foreign_keys_checked_against_the_transactions_own_rows() -> None:
    """The two older keys a posting satisfies with rows it creates itself.

    A posting writes a journal entry, its lines and its operation record in
    one transaction, and each of the two latter rows references the entry.
    Those references are now checked at COMMIT instead of statement by
    statement, like the reservation keys above: the order of the statements
    inside the transaction can no longer decide whether it succeeds.
    """
    lines_key = op.f("fk_journal_lines_journal_entries_entry_id")
    op.drop_constraint(lines_key, "journal_lines", type_="foreignkey")
    op.create_foreign_key(
        lines_key,
        "journal_lines",
        "journal_entries",
        ["entry_id", "posted_at"],
        ["entry_id", "posted_at"],
        ondelete="RESTRICT",
        deferrable=True,
        initially="DEFERRED",
    )
    operation_key = op.f("fk_posting_operations_journal_entries_journal_entry_id")
    op.drop_constraint(operation_key, "posting_operations", type_="foreignkey")
    op.create_foreign_key(
        operation_key,
        "posting_operations",
        "journal_entries",
        ["journal_entry_id"],
        ["entry_id"],
        ondelete="RESTRICT",
        deferrable=True,
        initially="DEFERRED",
    )


def _create_guards() -> None:
    """Hold terms are insert-only; an ended hold never changes; history stays."""
    op.execute(
        """
        CREATE FUNCTION reservations_forbid_rewrite() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION
                    'reservations rows are never deleted: attempted delete of reservation %',
                    OLD.reservation_id;
            END IF;
            IF OLD.reservation_id IS DISTINCT FROM NEW.reservation_id
                OR OLD.account_reference IS DISTINCT FROM NEW.account_reference
                OR OLD.operation_id IS DISTINCT FROM NEW.operation_id
                OR OLD.request_fingerprint IS DISTINCT FROM NEW.request_fingerprint
                OR OLD.currency IS DISTINCT FROM NEW.currency
                OR OLD.amount IS DISTINCT FROM NEW.amount
                OR OLD.created_at IS DISTINCT FROM NEW.created_at
                OR OLD.expires_at IS DISTINCT FROM NEW.expires_at
                OR OLD.reason IS DISTINCT FROM NEW.reason
                OR OLD.reference IS DISTINCT FROM NEW.reference
            THEN
                RAISE EXCEPTION
                    'reservation terms are insert-only: attempted rewrite of reservation %',
                    OLD.reservation_id;
            END IF;
            IF OLD.status <> 'ACTIVE' AND NEW IS DISTINCT FROM OLD THEN
                RAISE EXCEPTION
                    'reservation % is % and cannot change again (corrections are new entries)',
                    OLD.reservation_id, OLD.status;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_reservations_terms_immutable
            BEFORE UPDATE OR DELETE ON reservations
            FOR EACH ROW
            EXECUTE FUNCTION reservations_forbid_rewrite();
        """
    )
    # The audit trail reuses the schema's generic insert-only guard.
    op.execute(
        """
        CREATE TRIGGER trg_reservation_status_history_immutable
            BEFORE UPDATE OR DELETE ON reservation_status_history
            FOR EACH ROW
            EXECUTE FUNCTION ledger_forbid_rewrite();
        """
    )


def _apply_role_grants() -> None:
    """Least privilege: holds may be read, placed and ended; history only read."""
    op.execute("REVOKE ALL ON reservations, reservation_status_history FROM PUBLIC")
    op.execute("GRANT SELECT, INSERT, UPDATE ON reservations TO ledger_user")
    op.execute("GRANT SELECT, INSERT ON reservation_status_history TO ledger_user")


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "ix_reservation_status_history_reservation", table_name="reservation_status_history"
    )
    op.execute("DROP TRIGGER trg_reservation_status_history_immutable ON reservation_status_history")
    op.drop_table("reservation_status_history")
    op.drop_index("ix_reservations_due", table_name="reservations")
    op.drop_index("ix_reservations_active", table_name="reservations")
    op.execute("DROP TRIGGER trg_reservations_terms_immutable ON reservations")
    op.drop_table("reservations")
    op.execute("DROP FUNCTION IF EXISTS reservations_forbid_rewrite()")
    _restore_immediate_foreign_keys()
    op.drop_constraint(
        op.f("ck_ledger_accounts_reserved_non_negative"), "ledger_accounts", type_="check"
    )
    op.drop_constraint(
        op.f("ck_ledger_accounts_balance_above_floor"), "ledger_accounts", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_ledger_accounts_balance_above_floor"),
        "ledger_accounts",
        "balance >= min_balance",
    )
    op.drop_column("ledger_accounts", "reserved")


def _restore_immediate_foreign_keys() -> None:
    """Put the two older keys back as they were: checked statement by statement."""
    lines_key = op.f("fk_journal_lines_journal_entries_entry_id")
    op.drop_constraint(lines_key, "journal_lines", type_="foreignkey")
    op.create_foreign_key(
        lines_key,
        "journal_lines",
        "journal_entries",
        ["entry_id", "posted_at"],
        ["entry_id", "posted_at"],
        ondelete="RESTRICT",
    )
    operation_key = op.f("fk_posting_operations_journal_entries_journal_entry_id")
    op.drop_constraint(operation_key, "posting_operations", type_="foreignkey")
    op.create_foreign_key(
        operation_key,
        "posting_operations",
        "journal_entries",
        ["journal_entry_id"],
        ["entry_id"],
        ondelete="RESTRICT",
    )
