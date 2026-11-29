"""The ledger's read API: accounts, balances and statements.

Internal service API: every endpoint here is for services that hold
``accounts:read`` (see ``app.presentation.deps.require``). These are
queries other services give their customers and each other; nothing in
this router writes.
"""

from fastapi import APIRouter, Depends, Query

from app.application.ledger.ports import UnitOfWork
from app.application.ledger.queries.get_account import GetAccountHandler
from app.application.ledger.queries.get_balance import GetBalanceHandler
from app.application.ledger.queries.get_statement import (
    STATEMENT_DEFAULT_LIMIT,
    STATEMENT_MAX_LIMIT,
    GetStatementHandler,
)
from app.presentation.deps import (
    ACCESS_REFUSALS,
    Scope,
    get_uow,
    parse_account_reference,
    require,
)
from app.presentation.schemas.account import (
    AccountRead,
    BalanceRead,
    StatementLineRead,
    StatementPageRead,
    to_account_read,
)

#: Any service of the platform may read; nothing here writes.
router = APIRouter(
    prefix="/accounts",
    tags=["accounts"],
    responses=ACCESS_REFUSALS,
    dependencies=[Depends(require(Scope.ACCOUNTS_READ))],
)


@router.get("/{account_reference}", response_model=AccountRead)
def get_account(
    account_reference: str,
    uow: UnitOfWork = Depends(get_uow),
) -> AccountRead:
    """One account: its control account, its balance, its status."""
    return to_account_read(GetAccountHandler(uow).handle(parse_account_reference(account_reference)))


@router.get("/{account_reference}/balance", response_model=BalanceRead)
def get_balance(
    account_reference: str,
    uow: UnitOfWork = Depends(get_uow),
) -> BalanceRead:
    """An account's balance, what holds keep, and its available balance."""
    balance = GetBalanceHandler(uow).handle(parse_account_reference(account_reference))
    return BalanceRead(
        account_reference=str(balance.account),
        currency=balance.currency,
        balance=balance.balance,
        reserved=balance.reserved,
        available_balance=balance.available_balance,
        status=balance.status,
    )


@router.get("/{account_reference}/statement", response_model=StatementPageRead)
def get_statement(
    account_reference: str,
    limit: int = Query(
        default=STATEMENT_DEFAULT_LIMIT, ge=1, le=STATEMENT_MAX_LIMIT, description="Lines per page."
    ),
    cursor: str | None = Query(
        default=None, description="The ``next_cursor`` of the page before this one."
    ),
    uow: UnitOfWork = Depends(get_uow),
) -> StatementPageRead:
    """One page of an account's statement, newest first.

    Follow ``next_cursor`` to read further back. A cursor stays valid while
    new postings arrive: every line is shown exactly once across pages.
    """
    page = GetStatementHandler(uow).handle(
        parse_account_reference(account_reference), limit, cursor=cursor
    )
    return StatementPageRead(
        account_reference=str(page.account),
        currency=page.currency,
        normal_balance=page.normal_balance,
        lines=[
            StatementLineRead(
                entry_id=row.line.entry_id,
                line_no=row.line.line_no,
                posted_at=row.line.posted_at,
                operation_id=str(row.line.operation_id),
                direction=row.line.direction,
                amount=row.line.amount.amount,
                balance_after=row.balance_after,
                reverses_entry_id=row.line.reverses_entry_id,
            )
            for row in page.rows
        ],
        next_cursor=page.next_cursor,
        opening_balance=page.opening_balance,
        closing_balance=page.closing_balance,
    )
