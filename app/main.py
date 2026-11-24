import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from uuid import uuid4

from fastapi import FastAPI
from sqlalchemy import text
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.application.ledger.maintenance.expire_reservations import (
    ExpireReservationsHandler,
    run_reservation_sweep,
)
from app.infrastructure.config import Settings
from app.infrastructure.db.engine import create_db_engine, create_session_factory
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.infrastructure.http.correlation import request_id_var
from app.presentation.api.router import api_router
from app.presentation.api.v1 import health
from app.presentation.error_handlers import register_exception_handlers

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9@._-]{8,128}$")


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Echo a well-formed incoming X-Request-ID or mint a new one.

    The id lands in the request-id contextvar (so future outbound adapters
    forward it, CONTRACT-D D1) and is returned to the caller for tracing.
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        incoming = request.headers.get("x-request-id", "")
        request_id = incoming if _REQUEST_ID_PATTERN.fullmatch(incoming) else uuid4().hex
        request.state.request_id = request_id
        request_id_var.set(request_id)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    settings = application.state.settings
    engine = create_db_engine(settings)
    application.state.engine = engine
    application.state.session_factory = create_session_factory(engine)

    with engine.connect() as connection:
        database = connection.execute(text("SELECT current_database()")).scalar_one()
        version = connection.execute(text("SHOW server_version")).scalar_one()
    print(f"[startup] database connected: {database} (postgres {version})")

    # Holds whose time has passed are ended by a periodic sweep. Every write
    # on an account ends that account's lapsed holds itself, so the sweep is
    # only what keeps a quiet account's available balance from going stale;
    # its own failures are logged and never take the service down.
    sweep: asyncio.Task[None] | None = None
    if settings.reservation_sweep_enabled:
        sweep = asyncio.create_task(
            run_reservation_sweep(
                ExpireReservationsHandler(
                    lambda: SqlAlchemyUnitOfWork(application.state.session_factory)
                ),
                settings.reservation_sweep_interval_seconds,
            )
        )

    yield

    if sweep is not None:
        sweep.cancel()
        with suppress(asyncio.CancelledError):
            await sweep
        print("[shutdown] reservation sweep stopped")
    engine.dispose()
    print("[shutdown] database connections disposed")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=(
            "Authoritative financial record of the banking system: double-entry"
            " journal, ledger accounts, balances, reservations (holds),"
            " idempotent postings, reversals and reconciliation."
        ),
        openapi_tags=[
            {"name": "health", "description": "Liveness and readiness probes."},
            {
                "name": "accounts",
                "description": (
                    "Ledger accounts, their balances and their statements."
                    " Internal service API: requires the X-Service-Token header."
                ),
            },
            {
                "name": "reservations",
                "description": (
                    "Holds on an account's available balance: place, capture,"
                    " release. Internal service API: requires the"
                    " X-Service-Token header."
                ),
            },
        ],
        debug=settings.debug,
        lifespan=lifespan,
    )
    application.add_middleware(RequestIDMiddleware)
    # Root-level probes (the container health check hits /health/live); the
    # same endpoints and every business router are exposed under /api/v1.
    application.include_router(health.router)
    application.include_router(api_router)
    register_exception_handlers(application)
    application.state.settings = settings
    return application


app = create_app()
