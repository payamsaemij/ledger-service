"""ORM model of the ledger account — the row behind the balance projection."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.db.models.base import Base

#: Every status an account can have, in the order of ``LedgerAccountStatus``.
ACCOUNT_STATUS_VALUES = (
    "'PENDING_ACTIVATION', 'ACTIVE', 'FROZEN', 'BLOCKED', 'CLOSED', 'CLOSING'"
)


class LedgerAccountModel(Base):
    """One financial account: its control link, its guarded balance, its state.

    ``balance`` is a PROJECTION kept in the same transaction as the journal
    posting that moved it; ``reserved`` is the projection of the account's
    ACTIVE reservations (holds), kept in the same transaction as the
    reservation that changed it. What the account may still use is
    ``balance - reserved``, and that difference is what the floor guards.
    The optimistic ``version`` column turns every projection update into a
    compare-and-swap: SQLAlchemy adds ``WHERE version = <seen>`` to the
    UPDATE and raises StaleDataError when another transaction changed the
    row first.
    """

    __tablename__ = "ledger_accounts"
    __table_args__ = (
        CheckConstraint("normal_balance IN ('DEBIT', 'CREDIT')", name="normal_balance_values"),
        CheckConstraint(f"status IN ({ACCOUNT_STATUS_VALUES})", name="status_values"),
        CheckConstraint("min_balance >= 0", name="min_balance_non_negative"),
        CheckConstraint("reserved >= 0", name="reserved_non_negative"),
        # Held money is not spendable: what a posting or a new hold leaves
        # AVAILABLE must stay above the floor.
        CheckConstraint("balance - reserved >= min_balance", name="balance_above_floor"),
        # One ledger account per bank account. The ledger's own accounts,
        # and accounts no event provisioned, carry no bank-account id.
        Index(
            "uq_ledger_accounts_bank_account_id",
            "bank_account_id",
            unique=True,
            postgresql_where=text("bank_account_id IS NOT NULL"),
        ),
    )

    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    control_code: Mapped[str] = mapped_column(String(4))
    normal_balance: Mapped[str] = mapped_column(String(6))
    currency: Mapped[str] = mapped_column(CHAR(3), server_default="IRR")
    balance: Mapped[int] = mapped_column(BigInteger)
    reserved: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    min_balance: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    # Longest status value is "PENDING_ACTIVATION" (18 characters).
    status: Mapped[str] = mapped_column(String(24))
    # Cross-service reference (the Account Service bank-account id): a UUID
    # column, deliberately NO foreign key.
    bank_account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # When Account Service last set the status (the moment the lifecycle
    # event that set it happened). An event older than this is stale. NULL
    # for an account no lifecycle event has moved.
    status_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Optimistic locking of the balance projection. The domain does not own
    # the counter, so the mapper's own incrementing generator is used.
    version: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __mapper_args__ = {"version_id_col": version}
