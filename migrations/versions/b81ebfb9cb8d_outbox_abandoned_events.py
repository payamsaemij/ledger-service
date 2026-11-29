"""outbox: abandoned events

An outbox row the broker will never take as it is — a record it keeps
refusing — is set aside by the publisher instead of being retried forever
(Issue 14). ``abandoned_at`` says the row was set aside, and it is left out
of the publisher's scan until an operator re-queues it; ``last_error`` says
why the last publish failed, for every row that is waiting.

What an event says is still written once: the guard of the previous
revision covers these columns too, since it forbids every change to the
event itself and none to these. Two checks keep the new state honest: an
event is never published and abandoned both, and an abandoned one says why.

Revision ID: b81ebfb9cb8d
Revises: 05c680f908cf
Create Date: 2026-11-29 03:40:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b81ebfb9cb8d"
down_revision: str | Sequence[str] | None = "05c680f908cf"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("outbox_events", sa.Column("last_error", sa.Text(), nullable=True))
    op.add_column(
        "outbox_events", sa.Column("abandoned_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_outbox_events_not_published_and_abandoned"),
        "outbox_events",
        "abandoned_at IS NULL OR published_at IS NULL",
    )
    op.create_check_constraint(
        op.f("ck_outbox_events_abandoned_says_why"),
        "outbox_events",
        "abandoned_at IS NULL OR last_error IS NOT NULL",
    )
    # The publisher's scan: a row that was set aside does not wait.
    op.drop_index("ix_outbox_events_unpublished", table_name="outbox_events")
    op.create_index(
        "ix_outbox_events_unpublished",
        "outbox_events",
        ["position"],
        unique=False,
        postgresql_where=sa.text("published_at IS NULL AND abandoned_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_outbox_events_unpublished", table_name="outbox_events")
    op.create_index(
        "ix_outbox_events_unpublished",
        "outbox_events",
        ["position"],
        unique=False,
        postgresql_where=sa.text("published_at IS NULL"),
    )
    op.drop_constraint(
        op.f("ck_outbox_events_abandoned_says_why"), "outbox_events", type_="check"
    )
    op.drop_constraint(
        op.f("ck_outbox_events_not_published_and_abandoned"), "outbox_events", type_="check"
    )
    op.drop_column("outbox_events", "abandoned_at")
    op.drop_column("outbox_events", "last_error")
