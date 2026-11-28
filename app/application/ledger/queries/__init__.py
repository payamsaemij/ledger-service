"""Read-side use cases: an account, its balance, a reservation, a statement and
the outcome of an operation.

Queries never lock and never write. Each one opens a unit of work only to
read, and leaves it without committing.

This package replaced the module ``app.application.ledger.queries`` and
re-exports its names, so imports of that path keep working.
"""

from app.application.ledger.exceptions import InvalidStatementCursorError
from app.application.ledger.queries.get_account import GetAccountHandler
from app.application.ledger.queries.get_balance import AccountBalance, GetBalanceHandler
from app.application.ledger.queries.get_operation import GetOperationHandler
from app.application.ledger.queries.get_reservation import GetReservationHandler
from app.application.ledger.queries.get_statement import (
    STATEMENT_DEFAULT_LIMIT,
    STATEMENT_MAX_LIMIT,
    GetStatementHandler,
    StatementPage,
    StatementRow,
    groups_last,
)
from app.application.ledger.queries.statement_cursor import decode_cursor, encode_cursor

__all__ = [
    "AccountBalance",
    "GetAccountHandler",
    "GetBalanceHandler",
    "GetOperationHandler",
    "GetReservationHandler",
    "GetStatementHandler",
    "InvalidStatementCursorError",
    "STATEMENT_DEFAULT_LIMIT",
    "STATEMENT_MAX_LIMIT",
    "StatementPage",
    "StatementRow",
    "decode_cursor",
    "encode_cursor",
    "groups_last",
]
