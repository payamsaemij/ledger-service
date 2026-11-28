"""account events

The ledger listens to Account Service on Kafka and announces its own
events back (Issue 12). Both directions follow the platform's contract
(CONTRACT-C): a transactional outbox and a transactional inbox, over
at-least-once delivery. Three tables:

- ``outbox_events``: the ledger's own events. Each row is written in the
  same transaction as the change it describes and published after that
  commits. ``event_id`` is the envelope's ``event_id``, minted at write
  time, so a publish that is retried never looks like a new event.
  ``position`` is the write order, numbered by the database: every row of
  one transaction carries the same ``created_at``, so that cannot order
  them. What a row says is insert-only; ``published_at`` is stamped once
  and ``publish_attempts`` only counts up; a row is never deleted before
  it is published.
- ``processed_events``: the inbox. The consumer inserts the event id in
  the same transaction as its effect, so a redelivered event has no effect
  twice. Insert-only.
- ``deferred_account_events``: status events that reached the ledger
  before it had the account they name. Each is stamped applied — once, by
  the database's clock — when the account's provisioning applies it; what
  it says is insert-only.

Each event names an Account Service bank account by its id there; the
ledger finds the account behind it through
``ledger_accounts.bank_account_id``, unique since the revision before this
one.

Revision ID: 210fa8b951e9
Revises: 6ee4ed96d82d
Create Date: 2026-11-28 22:20:13

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "210fa8b951e9"
down_revision: str | Sequence[str] | None = "6ee4ed96d82d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "outbox_events",
        sa.Column(
            "position", sa.BigInteger(), sa.Identity(always=True), nullable=False
        ),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("aggregate_id", sa.Uuid(), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("publish_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.CheckConstraint(
            "publish_attempts >= 0", name=op.f("ck_outbox_events_attempts_non_negative")
        ),
        sa.PrimaryKeyConstraint("position", name=op.f("pk_outbox_events")),
        sa.UniqueConstraint("event_id", name=op.f("uq_outbox_events_event_id")),
    )
    op.create_index(
        "ix_outbox_events_unpublished",
        "outbox_events",
        ["position"],
        unique=False,
        postgresql_where=sa.text("published_at IS NULL"),
    )
    op.create_table(
        "processed_events",
        sa.Column(
            "event_id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column(
            "consumed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("handler_name", sa.String(length=100), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_processed_events")),
    )
    op.create_table(
        "deferred_account_events",
        sa.Column(
            "event_id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "applied_at IS NULL OR applied_at >= received_at",
            name=op.f("ck_deferred_account_events_applied_after_receipt"),
        ),
        sa.CheckConstraint(
            "note IS NULL OR applied_at IS NOT NULL",
            name=op.f("ck_deferred_account_events_noted_when_applied"),
        ),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_deferred_account_events")),
    )
    op.create_index(
        "ix_deferred_account_events_waiting",
        "deferred_account_events",
        ["account_id", "occurred_at"],
        unique=False,
        postgresql_where=sa.text("applied_at IS NULL"),
    )
    _create_guards()
    _apply_role_grants()


def _create_guards() -> None:
    """What an event says is written once; delivering and applying only stamp it."""
    op.execute(
        """
        CREATE FUNCTION outbox_events_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF OLD.published_at IS NULL THEN
                    RAISE EXCEPTION
                        'outbox event % was never published and cannot be deleted',
                        OLD.event_id;
                END IF;
                RETURN OLD;
            END IF;
            IF OLD.position IS DISTINCT FROM NEW.position
                OR OLD.event_id IS DISTINCT FROM NEW.event_id
                OR OLD.event_type IS DISTINCT FROM NEW.event_type
                OR OLD.aggregate_id IS DISTINCT FROM NEW.aggregate_id
                OR OLD.payload IS DISTINCT FROM NEW.payload
                OR OLD.created_at IS DISTINCT FROM NEW.created_at
            THEN
                RAISE EXCEPTION
                    'outbox event % says what it says: attempted rewrite', OLD.event_id;
            END IF;
            IF OLD.published_at IS NOT NULL
                AND NEW.published_at IS DISTINCT FROM OLD.published_at
            THEN
                RAISE EXCEPTION
                    'outbox event % is already published; that is never rewritten',
                    OLD.event_id;
            END IF;
            IF NEW.publish_attempts < OLD.publish_attempts THEN
                RAISE EXCEPTION
                    'outbox event %: publish attempts are never counted down', OLD.event_id;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_outbox_events_guard
            BEFORE UPDATE OR DELETE ON outbox_events
            FOR EACH ROW
            EXECUTE FUNCTION outbox_events_guard();
        """
    )
    # The inbox is history: it reuses the schema's generic insert-only guard.
    op.execute(
        """
        CREATE TRIGGER trg_processed_events_immutable
            BEFORE UPDATE OR DELETE ON processed_events
            FOR EACH ROW
            EXECUTE FUNCTION ledger_forbid_rewrite();
        """
    )
    op.execute(
        """
        CREATE FUNCTION deferred_account_events_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION
                    'deferred account events are never deleted: attempted delete of event %',
                    OLD.event_id;
            END IF;
            IF OLD.event_id IS DISTINCT FROM NEW.event_id
                OR OLD.account_id IS DISTINCT FROM NEW.account_id
                OR OLD.occurred_at IS DISTINCT FROM NEW.occurred_at
                OR OLD.payload IS DISTINCT FROM NEW.payload
                OR OLD.received_at IS DISTINCT FROM NEW.received_at
            THEN
                RAISE EXCEPTION
                    'deferred account event % says what it says: attempted rewrite',
                    OLD.event_id;
            END IF;
            IF OLD.applied_at IS NOT NULL AND NEW IS DISTINCT FROM OLD THEN
                RAISE EXCEPTION
                    'deferred account event % is already applied and cannot change again',
                    OLD.event_id;
            END IF;
            IF NEW.applied_at IS NULL AND NEW IS DISTINCT FROM OLD THEN
                RAISE EXCEPTION
                    'deferred account event % changes only by being applied', OLD.event_id;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_deferred_account_events_guard
            BEFORE UPDATE OR DELETE ON deferred_account_events
            FOR EACH ROW
            EXECUTE FUNCTION deferred_account_events_guard();
        """
    )


def _apply_role_grants() -> None:
    """Least privilege for the application role.

    Everything is read and written; the outbox and the deferred events are
    updated (stamped as published or applied); nothing is deleted. The
    triggers above are the enforcement; these grants state the same policy.
    """
    op.execute(
        "REVOKE ALL ON outbox_events, processed_events, deferred_account_events FROM PUBLIC"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON outbox_events TO ledger_user")
    op.execute("GRANT SELECT, INSERT ON processed_events TO ledger_user")
    op.execute("GRANT SELECT, INSERT, UPDATE ON deferred_account_events TO ledger_user")


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_deferred_account_events_guard ON deferred_account_events")
    op.execute("DROP FUNCTION IF EXISTS deferred_account_events_guard()")
    op.drop_index("ix_deferred_account_events_waiting", table_name="deferred_account_events")
    op.drop_table("deferred_account_events")
    op.execute("DROP TRIGGER trg_processed_events_immutable ON processed_events")
    op.drop_table("processed_events")
    op.execute("DROP TRIGGER trg_outbox_events_guard ON outbox_events")
    op.execute("DROP FUNCTION IF EXISTS outbox_events_guard()")
    op.drop_index("ix_outbox_events_unpublished", table_name="outbox_events")
    op.drop_table("outbox_events")
