"""ORM models of reservations (holds) and their audit trail."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.db.models.base import Base

RESERVATION_STATUS_VALUES = "'ACTIVE', 'CAPTURED', 'RELEASED', 'EXPIRED'"


class ReservationModel(Base):
    """A hold on part of an account's balance, and how it ended.

    A hold is not money movement: nothing here is a journal line. The
    account's ``reserved`` projection is changed in the same transaction as
    the row here. The status and the outcome may change (once: ACTIVE is the
    only state a reservation leaves); the hold's terms never do (trigger).
    """

    __tablename__ = "reservations"
    __table_args__ = (
        # One hold per creating operation id: a retried request cannot hold twice.
        UniqueConstraint("operation_id"),
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(f"status IN ({RESERVATION_STATUS_VALUES})", name="status_values"),
        CheckConstraint("expires_at > created_at", name="expires_after_creation"),
        CheckConstraint(
            "(status = 'CAPTURED' AND captured_amount IS NOT NULL AND captured_amount > 0"
            " AND captured_amount <= amount AND journal_entry_id IS NOT NULL"
            " AND ended_at IS NOT NULL)"
            " OR (status <> 'CAPTURED' AND captured_amount IS NULL"
            " AND journal_entry_id IS NULL)",
            name="outcome_matches_status",
        ),
        CheckConstraint(
            "(status = 'ACTIVE' AND ended_at IS NULL)"
            " OR (status <> 'ACTIVE' AND ended_at IS NOT NULL)",
            name="ended_iff_not_active",
        ),
        # Every decrease of an account is checked against its ACTIVE holds.
        Index("ix_reservations_active", "account_reference", postgresql_where=text("status = 'ACTIVE'")),
        # The expiry sweep looks for holds whose time has passed.
        Index("ix_reservations_due", "expires_at", postgresql_where=text("status = 'ACTIVE'")),
    )

    reservation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_reference: Mapped[str] = mapped_column(
        ForeignKey("ledger_accounts.reference", ondelete="RESTRICT")
    )
    # The caller's operation id of the request that placed the hold.
    operation_id: Mapped[str] = mapped_column(String(128))
    request_fingerprint: Mapped[str] = mapped_column(CHAR(64))
    currency: Mapped[str] = mapped_column(CHAR(3), server_default="IRR")
    amount: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    captured_amount: Mapped[int | None] = mapped_column(BigInteger)
    journal_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "journal_entries.entry_id",
            ondelete="RESTRICT",
            # Checked at COMMIT: a capture posts the entry in this same
            # transaction, so the order of the statements cannot matter.
            deferrable=True,
            initially="DEFERRED",
        )
    )
    reason: Mapped[str | None] = mapped_column(Text)
    # The caller's business reference (a transfer id, a loan id, ...).
    reference: Mapped[str | None] = mapped_column(String(128))


class ReservationHistoryModel(Base):
    """One transition of a reservation, kept forever.

    Insert-only (trigger): the audit trail is written in the same
    transaction as the change it describes and is never rewritten.
    """

    __tablename__ = "reservation_status_history"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(
            f"from_status IS NULL OR from_status IN ({RESERVATION_STATUS_VALUES})",
            name="from_status_values",
        ),
        CheckConstraint(f"to_status IN ({RESERVATION_STATUS_VALUES})", name="to_status_values"),
        # A placement, or the one step out of ACTIVE: nothing else is a
        # change. ``from_status IS NOT NULL`` matters: a bare comparison with
        # NULL is UNKNOWN, and a CHECK lets UNKNOWN through.
        CheckConstraint(
            "(from_status IS NULL AND to_status = 'ACTIVE')"
            " OR (from_status IS NOT NULL AND from_status = 'ACTIVE'"
            " AND to_status <> 'ACTIVE')",
            name="legal_transition",
        ),
        Index("ix_reservation_status_history_reservation", "reservation_id", "changed_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "reservations.reservation_id",
            ondelete="RESTRICT",
            # Checked at COMMIT: the record of a placement is written in the
            # same transaction as the reservation it describes.
            deferrable=True,
            initially="DEFERRED",
        )
    )
    # A copy of the reservation's account, so a whole account's history of
    # holds can be read without joining.
    account_reference: Mapped[str] = mapped_column(
        ForeignKey("ledger_accounts.reference", ondelete="RESTRICT")
    )
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str] = mapped_column(String(16))
    amount: Mapped[int] = mapped_column(BigInteger)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(Text)
