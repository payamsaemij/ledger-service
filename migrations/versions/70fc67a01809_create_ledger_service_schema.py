"""create ledger service schema

The ledger's four tables in one revision: the balance projection
(``ledger_accounts``), the journal (``journal_entries`` and its immutable
``journal_lines``) and the idempotency record (``posting_operations``),
plus the database's own share of the financial invariants:

- immutability triggers: journal entries, journal lines and posting
  operations are insert-only. A wrong posting is corrected by a new
  reversing entry, never by editing history, and the outcome of an
  operation id is final.
- the deferred ``journal_lines_balanced`` constraint trigger: a
  transaction whose entry does not balance (debits == credits, checked
  per entry) cannot commit, whichever program wrote the lines.
- least-privilege grants for the application role.

Revision ID: 70fc67a01809
Revises:
Create Date: 2026-11-22 16:04:55.211437

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "70fc67a01809"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "ledger_accounts",
        sa.Column("reference", sa.String(length=64), nullable=False),
        sa.Column("control_code", sa.String(length=4), nullable=False),
        sa.Column("normal_balance", sa.String(length=6), nullable=False),
        sa.Column("currency", sa.CHAR(length=3), server_default="IRR", nullable=False),
        sa.Column("balance", sa.BigInteger(), nullable=False),
        sa.Column("min_balance", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        # Cross-service reference (Account Service): a value, never a key.
        sa.Column("bank_account_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "normal_balance IN ('DEBIT', 'CREDIT')",
            name=op.f("ck_ledger_accounts_normal_balance_values"),
        ),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'SUSPENDED', 'CLOSED')",
            name=op.f("ck_ledger_accounts_status_values"),
        ),
        sa.CheckConstraint("min_balance >= 0", name=op.f("ck_ledger_accounts_min_balance_non_negative")),
        sa.CheckConstraint(
            "balance >= min_balance", name=op.f("ck_ledger_accounts_balance_above_floor")
        ),
        sa.PrimaryKeyConstraint("reference", name=op.f("pk_ledger_accounts")),
    )
    op.create_table(
        "journal_entries",
        sa.Column("entry_id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.String(length=128), nullable=False),
        sa.Column("currency", sa.CHAR(length=3), nullable=False),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reverses_entry_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(
            ["reverses_entry_id"],
            ["journal_entries.entry_id"],
            name=op.f("fk_journal_entries_journal_entries_reverses_entry_id"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("entry_id", name=op.f("pk_journal_entries")),
        # One entry per operation id.
        sa.UniqueConstraint("operation_id", name=op.f("uq_journal_entries_operation_id")),
    )
    op.create_index("ix_journal_entries_posted_at", "journal_entries", ["posted_at"], unique=False)
    op.create_table(
        "journal_lines",
        sa.Column("line_id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("entry_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.SmallInteger(), nullable=False),
        sa.Column("account_reference", sa.String(length=64), nullable=False),
        sa.Column("direction", sa.String(length=6), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "direction IN ('DEBIT', 'CREDIT')", name=op.f("ck_journal_lines_direction_values")
        ),
        sa.CheckConstraint("amount > 0", name=op.f("ck_journal_lines_amount_positive")),
        sa.ForeignKeyConstraint(
            ["account_reference"],
            ["ledger_accounts.reference"],
            name=op.f("fk_journal_lines_ledger_accounts_account_reference"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["entry_id"],
            ["journal_entries.entry_id"],
            name=op.f("fk_journal_lines_journal_entries_entry_id"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("line_id", name=op.f("pk_journal_lines")),
        sa.UniqueConstraint("entry_id", "line_no", name="uq_journal_lines_entry_position"),
    )
    op.create_index(
        "ix_journal_lines_account", "journal_lines", ["account_reference", "entry_id"], unique=False
    )
    op.create_table(
        "posting_operations",
        sa.Column("operation_id", sa.String(length=128), nullable=False),
        sa.Column("request_fingerprint", sa.CHAR(length=64), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("journal_entry_id", sa.Uuid(), nullable=True),
        sa.Column("rejection_reason", sa.String(length=24), nullable=True),
        sa.Column("rejection_detail", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "rejection_reason IN ('INSUFFICIENT_FUNDS', 'ACCOUNT_INELIGIBLE')",
            name=op.f("ck_posting_operations_rejection_reason_values"),
        ),
        sa.CheckConstraint(
            "(journal_entry_id IS NOT NULL AND rejection_reason IS NULL)"
            " OR (journal_entry_id IS NULL AND rejection_reason IS NOT NULL)",
            name=op.f("ck_posting_operations_exactly_one_outcome"),
        ),
        sa.ForeignKeyConstraint(
            ["journal_entry_id"],
            ["journal_entries.entry_id"],
            name=op.f("fk_posting_operations_journal_entries_journal_entry_id"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("operation_id", name=op.f("pk_posting_operations")),
    )
    _create_immutability_guards()
    _create_balance_guard()
    _apply_role_grants()


def _create_immutability_guards() -> None:
    """Posted history and operation outcomes are insert-only.

    One trigger function serves all three tables: any UPDATE or DELETE of a
    row raises, so the transaction rolls back. (TRUNCATE is not covered on
    purpose: it does not fire row-level triggers and the integration suite
    relies on it for isolation.)
    """
    op.execute(
        """
        CREATE FUNCTION ledger_forbid_rewrite() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION
                '% is immutable: attempted % (corrections are new entries, never rewrites)',
                TG_TABLE_NAME, TG_OP;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_journal_entries_immutable
            BEFORE UPDATE OR DELETE ON journal_entries
            FOR EACH ROW
            EXECUTE FUNCTION ledger_forbid_rewrite();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_journal_lines_immutable
            BEFORE UPDATE OR DELETE ON journal_lines
            FOR EACH ROW
            EXECUTE FUNCTION ledger_forbid_rewrite();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_posting_operations_immutable
            BEFORE UPDATE OR DELETE ON posting_operations
            FOR EACH ROW
            EXECUTE FUNCTION ledger_forbid_rewrite();
        """
    )


def _create_balance_guard() -> None:
    """A journal entry that does not balance cannot be committed.

    The domain refuses to build an unbalanced entry, but the database must
    not have to trust the application: the constraint trigger runs at
    COMMIT (deferred, so the lines may be inserted one by one) and re-checks
    each entry the transaction wrote lines for. Every line of an entry
    carries the entry's currency, so the check is per currency.
    """
    op.execute(
        """
        CREATE FUNCTION ledger_assert_entry_balanced() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            debits bigint;
            credits bigint;
        BEGIN
            SELECT
                COALESCE(sum(amount) FILTER (WHERE direction = 'DEBIT'), 0),
                COALESCE(sum(amount) FILTER (WHERE direction = 'CREDIT'), 0)
            INTO debits, credits
            FROM journal_lines
            WHERE entry_id = NEW.entry_id;

            IF debits <> credits THEN
                RAISE EXCEPTION
                    'journal entry % is unbalanced: debits %, credits %',
                    NEW.entry_id, debits, credits;
            END IF;
            RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER journal_lines_balanced
            AFTER INSERT ON journal_lines
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW
            EXECUTE FUNCTION ledger_assert_entry_balanced();
        """
    )


def _apply_role_grants() -> None:
    """Least privilege for the application role.

    The role reads everything, inserts journal and operation rows, updates
    only the balance projection, and never deletes. (The triggers above are
    the enforcement; these grants document the same policy.)
    """
    op.execute(
        "REVOKE ALL ON ledger_accounts, journal_entries, journal_lines,"
        " posting_operations FROM PUBLIC"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON ledger_accounts TO ledger_user")
    op.execute(
        "GRANT SELECT, INSERT ON journal_entries, journal_lines, posting_operations"
        " TO ledger_user"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("posting_operations")
    op.drop_index("ix_journal_lines_account", table_name="journal_lines")
    op.drop_table("journal_lines")
    op.drop_table("ledger_accounts")
    op.drop_index("ix_journal_entries_posted_at", table_name="journal_entries")
    op.drop_table("journal_entries")
    op.execute("DROP FUNCTION IF EXISTS ledger_forbid_rewrite()")
    op.execute("DROP FUNCTION IF EXISTS ledger_assert_entry_balanced()")
