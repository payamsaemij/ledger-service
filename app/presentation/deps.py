"""Presentation dependencies: database access, unit of work, service auth.

Authentication here is service-to-service: the ledger's API is called by
other services, never by customers, and a caller proves what it is with its
own ``X-Service-Token`` — which also says which service it is.
Authorization is a separate question, asked per endpoint: a service may do
only what its scopes allow (``app.application.ledger.authorization``). The
health probes stay open (the platform's health checks carry no
credentials).
"""

import secrets
from collections.abc import Callable, Generator

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy.orm import Session, sessionmaker

from app.application.ledger.authorization import Scope, Service
from app.application.ledger.maintenance.reconcile import ReconciliationState
from app.application.ledger.ports import PostingMetrics, UnitOfWork
from app.domain.ledger import AccountReference, JournalLine, Money, OperationId
from app.domain.ledger.value_objects.currency import Currency
from app.infrastructure.config import Settings
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.presentation.schemas.journal import JournalLineRequest

#: Named in the OpenAPI document, so every protected endpoint shows it.
_service_token = APIKeyHeader(
    name="X-Service-Token",
    auto_error=False,  # answered below with one fixed detail, whatever is wrong
    scheme_name="ServiceToken",
    description="The calling service's own secret, as configured in SERVICE_TOKENS.",
)

#: What every protected endpoint may answer besides what it is for; routers
#: add these to their operations, so the contract documents them.
ACCESS_REFUSALS = {
    401: {"description": "No X-Service-Token, a wrong one, or one the ledger does not know."},
    403: {"description": "The calling service is known, and is not allowed to do this."},
}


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


def get_posting_metrics(request: Request) -> PostingMetrics:
    """What the ledger counts of the postings it answers, kept in the application's registry."""
    return request.app.state.posting_metrics


def authenticate_service(
    x_service_token: str | None = Security(_service_token),
    settings: Settings = Depends(get_settings),
) -> Service:
    """Which service is calling: the one whose secret the request carries.

    The presented token is compared with every service's secret, whichever
    it matches and whether it matches at all, and each comparison runs in
    constant time: how long this takes says nothing about the secrets. The
    answer is the same whether the header is missing, wrong, or names no
    service the ledger knows. Secrets are unique to a service (the settings
    insist), so exactly one can match; none is ever logged.
    """
    presented = b"" if x_service_token is None else x_service_token.encode("utf-8")
    known = [
        name
        for name, credential in settings.services.items()
        if secrets.compare_digest(presented, credential.token.get_secret_value().encode("utf-8"))
    ]
    if len(known) != 1:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid or missing service token",
        )
    return Service(name=known[0], scopes=settings.services[known[0]].scopes)


def require(*scopes: Scope) -> Callable[..., Service]:
    """A dependency for an endpoint: the calling service must hold every scope.

    A service without one of them is refused with ``403``. It is who it says
    it is — and may not do this.
    """

    def allowed(service: Service = Depends(authenticate_service)) -> Service:
        refuse_unless(service, *scopes)
        return service

    return allowed


def refuse_unless(service: Service, *scopes: Scope) -> None:
    """``403`` unless ``service`` holds every one of ``scopes``; for endpoints
    whose scope depends on the request (which kind of operation is posted)."""
    missing = service.lacks(*scopes)
    if missing:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{service.name} may not do this: it lacks {', '.join(scope.value for scope in missing)}",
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
