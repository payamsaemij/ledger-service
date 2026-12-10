"""outbox: the trace an event was recorded in

An event keeps the context of the trace it was recorded in, in
``trace_parent`` — a ``traceparent``, as W3C Trace Context writes it — so
that it travels with the record, in the record's ``traceparent`` header,
and the service that consumes the event processes it in the trace of the
request that caused it (banking-observability, Milestone 4 — Issue 2). The
column is nullable: an event recorded where no span was open — no endpoint
was configured, or a pass outside every request wrote it — keeps none, and
so does every row written before this revision.

The trace an event was recorded in is part of what the event says, and is
written once with it: ``outbox_events_guard`` takes the new column among
those it refuses to see rewritten. The function is made again here with
the body ``210fa8b951e9`` gave it and that one line more, and on the way
down with the body it had — before the column goes, which the guard would
otherwise go on naming.

Revision ID: 3bc39366fbab
Revises: 51e697b9d0a2
Create Date: 2026-12-10 01:18:20

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3bc39366fbab"
down_revision: str | Sequence[str] | None = "51e697b9d0a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: What of an event, after its position, the guard refuses to see rewritten.
_WRITTEN_ONCE = """\
                OR OLD.event_id IS DISTINCT FROM NEW.event_id
                OR OLD.event_type IS DISTINCT FROM NEW.event_type
                OR OLD.aggregate_id IS DISTINCT FROM NEW.aggregate_id
                OR OLD.payload IS DISTINCT FROM NEW.payload
                OR OLD.created_at IS DISTINCT FROM NEW.created_at
"""
#: The trace the event was recorded in, which the guard refuses to see rewritten besides.
_THE_TRACE = """\
                OR OLD.trace_parent IS DISTINCT FROM NEW.trace_parent
"""
#: ``_WRITTEN_ONCE``, and the trace the event was recorded in.
_WRITTEN_ONCE_WITH_THE_TRACE = _WRITTEN_ONCE + _THE_TRACE

#: The guard of the outbox: the body ``210fa8b951e9`` gave it, with
#: ``written_once`` between its first line and its ``THEN``.
_GUARD = """
        CREATE OR REPLACE FUNCTION outbox_events_guard() RETURNS trigger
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
{written_once}            THEN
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


def upgrade() -> None:
    op.add_column("outbox_events", sa.Column("trace_parent", sa.String(length=55), nullable=True))
    op.execute(_GUARD.format(written_once=_WRITTEN_ONCE_WITH_THE_TRACE))


def downgrade() -> None:
    # The guard first: it names the column, and would refuse every change to
    # a row once the column is gone.
    op.execute(_GUARD.format(written_once=_WRITTEN_ONCE))
    op.drop_column("outbox_events", "trace_parent")
