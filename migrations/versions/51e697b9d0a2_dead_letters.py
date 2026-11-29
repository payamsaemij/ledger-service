"""dead letters

A message the consumer gave up on — one it could never process, or one
that kept failing for as long as the delivery policy waits — is kept in
``dead_letter_events``, whole, before the offset of that message is
committed (Issue 14). So a message is either applied, or it is in this
table: nothing is lost by being skipped, and a replay hands it back to the
handler once its cause is fixed.

What arrived, and why it failed, are written once, and nothing is ever
deleted. Only a replay changes a row: it counts the attempt, stamps when,
and says once the event was applied. A row replayed to success changes no
more. The role may read, keep and replay; it may not delete.

Revision ID: 51e697b9d0a2
Revises: b81ebfb9cb8d
Create Date: 2026-11-29 03:50:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "51e697b9d0a2"
down_revision: str | Sequence[str] | None = "b81ebfb9cb8d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "dead_letter_events",
        sa.Column(
            "dead_letter_id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("event_id", sa.Uuid(), nullable=True),
        sa.Column("topic", sa.String(length=249), nullable=False),
        sa.Column("partition", sa.Integer(), nullable=False),
        sa.Column("topic_offset", sa.BigInteger(), nullable=False),
        sa.Column("handler_name", sa.String(length=100), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=True),
        sa.Column("schema_version", sa.Integer(), nullable=True),
        sa.Column("key", sa.Text(), nullable=True),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("failure", sa.String(length=24), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column(
            "failed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("replay_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_replay_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("replayed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "failure IN ('UNPROCESSABLE', 'RETRIES_EXHAUSTED')",
            name=op.f("ck_dead_letter_events_failure_values"),
        ),
        sa.CheckConstraint("attempts > 0", name=op.f("ck_dead_letter_events_attempts_positive")),
        sa.CheckConstraint(
            "replay_attempts >= 0", name=op.f("ck_dead_letter_events_replay_attempts_non_negative")
        ),
        sa.CheckConstraint(
            "replay_attempts = 0 OR last_replay_at IS NOT NULL",
            name=op.f("ck_dead_letter_events_replayed_only_after_a_replay"),
        ),
        sa.CheckConstraint(
            "last_replay_at IS NULL OR replay_attempts > 0",
            name=op.f("ck_dead_letter_events_stamped_only_with_a_replay"),
        ),
        sa.CheckConstraint(
            "replayed_at IS NULL OR replay_attempts > 0",
            name=op.f("ck_dead_letter_events_resolved_by_a_replay"),
        ),
        sa.PrimaryKeyConstraint("dead_letter_id", name=op.f("pk_dead_letter_events")),
        sa.UniqueConstraint("event_id", name=op.f("uq_dead_letter_events_event_id")),
        sa.UniqueConstraint(
            "topic", "partition", "topic_offset", name=op.f("uq_dead_letter_events_origin")
        ),
    )
    op.create_index(
        "ix_dead_letter_events_waiting",
        "dead_letter_events",
        ["failed_at"],
        unique=False,
        postgresql_where=sa.text("replayed_at IS NULL"),
    )
    _create_guard()
    _apply_role_grants()


def _create_guard() -> None:
    """What arrived, and why it failed, are written once; only a replay changes a row."""
    op.execute(
        """
        CREATE FUNCTION dead_letter_events_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION
                    'dead letters are never deleted: attempted delete of dead letter %',
                    OLD.dead_letter_id;
            END IF;
            IF OLD.dead_letter_id IS DISTINCT FROM NEW.dead_letter_id
                OR OLD.event_id IS DISTINCT FROM NEW.event_id
                OR OLD.topic IS DISTINCT FROM NEW.topic
                OR OLD.partition IS DISTINCT FROM NEW.partition
                OR OLD.topic_offset IS DISTINCT FROM NEW.topic_offset
                OR OLD.handler_name IS DISTINCT FROM NEW.handler_name
                OR OLD.event_type IS DISTINCT FROM NEW.event_type
                OR OLD.schema_version IS DISTINCT FROM NEW.schema_version
                OR OLD.key IS DISTINCT FROM NEW.key
                OR OLD.value IS DISTINCT FROM NEW.value
                OR OLD.failure IS DISTINCT FROM NEW.failure
                OR OLD.reason IS DISTINCT FROM NEW.reason
                OR OLD.attempts IS DISTINCT FROM NEW.attempts
                OR OLD.failed_at IS DISTINCT FROM NEW.failed_at
            THEN
                RAISE EXCEPTION
                    'dead letter % says what it says: attempted rewrite', OLD.dead_letter_id;
            END IF;
            IF NEW IS NOT DISTINCT FROM OLD THEN
                RETURN NEW;
            END IF;
            IF OLD.replayed_at IS NOT NULL THEN
                RAISE EXCEPTION
                    'dead letter % is already replayed and cannot change again',
                    OLD.dead_letter_id;
            END IF;
            IF NEW.replay_attempts IS DISTINCT FROM OLD.replay_attempts + 1
                OR NEW.last_replay_at IS NULL
                OR (OLD.last_replay_at IS NOT NULL AND NEW.last_replay_at <= OLD.last_replay_at)
            THEN
                RAISE EXCEPTION
                    'dead letter % changes only by a replay: one attempt more, stamped later than the last',
                    OLD.dead_letter_id;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_dead_letter_events_guard
            BEFORE UPDATE OR DELETE ON dead_letter_events
            FOR EACH ROW
            EXECUTE FUNCTION dead_letter_events_guard();
        """
    )


def _apply_role_grants() -> None:
    """Least privilege for the application role: it may keep and replay, never delete."""
    op.execute("REVOKE ALL ON dead_letter_events FROM PUBLIC")
    op.execute("GRANT SELECT, INSERT, UPDATE ON dead_letter_events TO ledger_user")


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_dead_letter_events_guard ON dead_letter_events")
    op.execute("DROP FUNCTION IF EXISTS dead_letter_events_guard()")
    op.drop_index("ix_dead_letter_events_waiting", table_name="dead_letter_events")
    op.drop_table("dead_letter_events")
