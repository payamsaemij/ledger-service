"""Presentation dependencies: database access, unit of work, service auth.

Authentication here is service-to-service: the ledger's API is called by
other services, never by customers, and a caller proves what it is with
the shared ``X-Service-Token``. Possession of the token is necessary for
every business endpoint; the health probes stay open (the platform's
health checks carry no credentials).
"""

import secrets
from collections.abc import Generator

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy.orm import Session, sessionmaker

from app.application.ledger.maintenance.reconcile import ReconciliationState
from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import AccountReference, JournalLine, Money, OperationId
from app.domain.ledger.value_objects.currency import Currency
from app.infrastructure.config import Settings
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.presentation.schemas.journal import JournalLineRequest

#: Named in the OpenAPI document, so every protected endpoint shows it.
_service_token = APIKeyHeader(
    name="X-Service-Token",
    auto_error=False,  # answered below with one fixed detail, whatever is wrong
    description="Shared secret of the platform's services.",
)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_session(request: Request) -> Generator[Session]:
    session = request.app.state.session_factory()
    try:
        yield session
    finally:
        session.close()


def get_session_factory(request: Request) -> sessionmaker[Session]:
    """The application's session factory, for what runs in transactions of its own."""
    return request.app.state.session_factory


def get_reconciliation_state(request: Request) -> ReconciliationState:
    """What the service remembers of reconciliation: its last report."""
    return request.app.state.reconciliation


def get_uow(request: Request) -> UnitOfWork:
    """A fresh unit of work per request."""
    return SqlAlchemyUnitOfWork(request.app.state.session_factory)


def require_service_token(
    x_service_token: str | None = Security(_service_token),
    settings: Settings = Depends(get_settings),
) -> None:
    """Refuse the request unless it carries the shared service token.

    The comparison runs in constant time, and the answer is the same
    whether the token is missing or merely wrong: a caller learns nothing
    about the secret from the response. The token itself is never logged.
    """
    if x_service_token is None or not secrets.compare_digest(
        x_service_token.encode("utf-8"), settings.service_token.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid or missing service token",
        )


def parse_account_reference(value: str) -> AccountReference:
    """A request's account reference (422 when the string cannot be one)."""
    try:
        return AccountReference(value)
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
        ) from error


def parse_journal_line(request: JournalLineRequest) -> JournalLine:
    """One leg of the journal entry a caller sends (422 when its account cannot be one)."""
    return JournalLine(
        parse_account_reference(request.account_reference),
        request.direction,
        Money(request.amount, Currency.IRR),
    )


def parse_operation_id(value: str) -> OperationId:
    """An operation id in a request path (422 when the string cannot be one)."""
    try:
        return OperationId(value)
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
        ) from error
