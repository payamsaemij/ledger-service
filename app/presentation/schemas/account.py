"""HTTP schemas of the ledger's read API.

Amounts are integers in minor units of the stated currency (Rials for
``IRR``); times are UTC. ``direction`` is the bookkeeping side as it was
posted — what it does to the account follows the account's
``normal_balance`` (a DEBIT lowers a credit-normal account, a credit-normal
one is raised by a CREDIT). ``balance_after`` makes the effect explicit on
every statement line. An account's ``available_balance`` is its ``balance``
minus its ``reserved``.
"""

from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator

from app.domain.ledger import Direction, LedgerAccountStatus
from app.domain.ledger.value_objects.currency import Currency


class AccountRead(BaseModel):
    """A ledger account as the ledger sees it."""

    model_config = ConfigDict(from_attributes=True)

    account_reference: str
    control_code: str
    normal_balance: Direction
    currency: Currency
    balance: int
    #: The part of the balance held by active reservations.
    reserved: int
    available_balance: int
    status: LedgerAccountStatus
    bank_account_id: UUID | None


class BalanceRead(BaseModel):
    """An account's ledger balance, what holds keep, and what is available."""

    account_reference: str
    currency: Currency
    balance: int
    #: The part of the balance held by active reservations.
    reserved: int
    available_balance: int
    status: LedgerAccountStatus


class StatementLineRead(BaseModel):
    """One line of a statement, with the balance it left behind."""

    entry_id: UUID
    line_no: int
    posted_at: datetime
    operation_id: str
    direction: Direction
    amount: int
    balance_after: int
    reverses_entry_id: UUID | None = None

    @field_validator("posted_at")
    @classmethod
    def _in_utc(cls, value: datetime) -> datetime:
        # The connection may hand back the timestamp in the server's time
        # zone; the API always speaks UTC.
        return value.astimezone(UTC)


class StatementPageRead(BaseModel):
    """One page of an account's statement, newest first.

    Follow ``next_cursor`` to read further back; it is ``null`` once the
    beginning of the account's history is reached. ``opening_balance`` is
    the balance before the page's oldest line and ``closing_balance`` the
    balance after its newest one, so the page always adds up.
    """

    account_reference: str
    currency: Currency
    normal_balance: Direction
    lines: list[StatementLineRead]
    next_cursor: str | None
    #: ``None`` on an empty page, which carries no balance information.
    opening_balance: int | None
    closing_balance: int | None


def to_account_read(account) -> AccountRead:
    return AccountRead(
        account_reference=str(account.reference),
        control_code=account.control_code,
        normal_balance=account.normal_balance,
        currency=account.currency,
        balance=account.balance.amount,
        reserved=account.reserved.amount,
        available_balance=account.available_balance.amount,
        status=account.status,
        bank_account_id=account.bank_account_id,
    )
