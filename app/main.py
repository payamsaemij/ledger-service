"""The application's entry point (``app.main:app``): lifespan and wiring."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from sqlalchemy import text

from app.application.ledger.maintenance.expire_reservations import (
    ExpireReservationsHandler,
    run_reservation_sweep,
)
from app.application.ledger.maintenance.provision_own_accounts import (
    ProvisionOwnAccountsHandler,
)
from app.application.ledger.maintenance.reconcile import (
    ReconcileLedgerHandler,
    ReconciliationState,
)
from app.infrastructure.application_metrics import PostingCounters
from app.infrastructure.config import Settings
from app.infrastructure.db.engine import create_db_engine, create_session_factory
from app.infrastructure.db.repositories.reconciliation import SqlAlchemyReconciliationQueries
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.infrastructure.events import ACCOUNT_EVENTS_TOPIC, LEDGER_EVENTS_TOPIC
from app.infrastructure.events.runtime import EventsRuntime, start_events_runtime
from app.infrastructure.http.correlation import current_request_id
from app.infrastructure.instrumentation import Instrumentation
from app.infrastructure.logging import configure_logging
from app.infrastructure.tracing import Tracing
from app.presentation.api.router import api_router
from app.presentation.api.v1 import health
from app.presentation.api.v1.instrumentation import router as instrumentation_router
from app.presentation.error_handlers import register_exception_handlers
from app.presentation.middleware import (
    RequestIDMiddleware,
    RequestLoggingMiddleware,
    RequestMetricsMiddleware,
    RequestTracingMiddleware,
)

logger = logging.getLogger(__name__)

#: What the service is called across the platform: by Compose, by Prometheus, in its log
#: and on its spans.
SERVICE_NAME = "ledger-service"

#: FastAPI's own OpenTelemetry bridge, switched off: it would write the path and the
#: query of a request on its span, and nothing in its settings leaves them out. The
#: request's span is the service's own, made by ``RequestTracingMiddleware``.
_NO_FRAMEWORK_TELEMETRY = {"tracing": False, "metrics": False, "logs": False}


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    settings = application.state.settings
    engine = create_db_engine(settings)
    application.state.engine = engine
    application.state.session_factory = create_session_factory(engine)
    application.state.instrumentation.watch_database(engine)
    application.state.tracing.watch_database(engine)

    def uow_factory() -> SqlAlchemyUnitOfWork:
        """A unit of work of the service's own (never of a request)."""
        return SqlAlchemyUnitOfWork(application.state.session_factory)

    with engine.connect() as connection:
        database = connection.execute(text("SELECT current_database()")).scalar_one()
        version = connection.execute(text("SHOW server_version")).scalar_one()
    logger.info("database connected", extra={"database": database, "server_version": version})

    # Before anything is answered: the ledger's own accounts (cash, loans,
    # settlements in transit, fee income, interest income) are what every
    # other account is posted against, and nothing opens them but this.
    # Several instances starting at once is safe — each opens the ones that
    # are missing, and finds the rest — and a database that cannot be
    # written here stops the start, as an unreadable one did above.
    opened = ProvisionOwnAccountsHandler(uow_factory()).handle()
    logger.info("the ledger's own accounts are present", extra={"opened": len(opened)})

    # Holds whose time has passed are ended by a periodic sweep. Every write
    # on an account ends that account's lapsed holds itself, so the sweep is
    # only what keeps a quiet account's available balance from going stale;
    # its own failures are logged and never take the service down.
    sweep: asyncio.Task[None] | None = None
    if settings.reservation_sweep_enabled:
        sweep = asyncio.create_task(
            run_reservation_sweep(
                ExpireReservationsHandler(uow_factory),
                settings.reservation_sweep_interval_seconds,
            )
        )

    # Account Service's events drive the lifecycle of the bank accounts the
    # ledger holds, and the ledger announces its own events back. Both
    # workers are gated by EVENTS_ENABLED. A broker outage never breaks
    # start-up or the app: each worker retries with backoff.
    events: EventsRuntime | None = None
    if settings.events_enabled:
        application.state.events = events = start_events_runtime(
            settings,
            application.state.session_factory,
            tracing=application.state.tracing,
            instrumentation=application.state.instrumentation,
        )

    # Reconciliation compares the ledger's records with each other and keeps
    # its last report for the metrics. It runs once before the service
    # answers, so the first scrape already has something to read, and then
    # every interval. A run that fails is logged and counted, and tried
    # again: it never keeps the service from starting.
    reconciliation = ReconciliationState(
        ReconcileLedgerHandler(SqlAlchemyReconciliationQueries(application.state.session_factory))
    )
    application.state.reconciliation = reconciliation
    reconciling: asyncio.Task[None] | None = None
    if settings.reconciliation_enabled:
        try:
            await asyncio.to_thread(reconciliation.run)
        except Exception:  # noqa: BLE001 - the service starts whatever the first run found
            logger.exception("the first reconciliation could not run; it is tried every interval")
        reconciling = asyncio.create_task(
            reconciliation.run_forever(settings.reconciliation_interval_seconds),
            name="ledger-reconciliation",
        )

    await application.state.instrumentation.start()
    yield
    await application.state.instrumentation.stop()

    if reconciling is not None:
        # Before the engine goes: a reconciliation reads the database.
        reconciling.cancel()
        with suppress(asyncio.CancelledError):
            await reconciling
        logger.info("reconciliation stopped")
    if sweep is not None:
        sweep.cancel()
        with suppress(asyncio.CancelledError):
            await sweep
        logger.info("reservation sweep stopped")
    if events is not None:
        # Before the engine goes: both workers open units of work.
        await events.stop()
        logger.info("events runtime stopped")
    engine.dispose()
    logger.info("database connections disposed")
    # Last: what the service made of its spans and has not sent yet.
    application.state.tracing.stop()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(SERVICE_NAME, request_id=current_request_id)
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
            {
                "name": "reconciliation",
                "description": (
                    "What the ledger's records say about each other, and rebuilding the"
                    " balance projections from their sources. Internal service API:"
                    " requires the X-Service-Token header."
                ),
            },
            {
                "name": "events",
                "description": (
                    "Event delivery: the dead letters waiting for a replay and the"
                    " abandoned events waiting to be re-queued. Internal service API:"
                    " requires the X-Service-Token header."
                ),
            },
            {
                "name": "metrics",
                "description": (
                    "The operational metrics in the Prometheus text format. Requires"
                    " the X-Service-Token header."
                ),
            },
            {
                "name": "operations",
                "description": (
                    "The bank's operations as other services post them (transfers,"
                    " loan disbursements and repayments), what the ledger recorded"
                    " under an operation id, and correcting a posted entry (a"
                    " reversal, an adjustment). Internal service API: requires the"
                    " X-Service-Token header."
                ),
            },
        ],
        debug=settings.debug,
        lifespan=lifespan,
        telemetry=_NO_FRAMEWORK_TELEMETRY,
    )
    application.add_middleware(RequestIDMiddleware)
    # The topics the ledger has on Kafka: every series of their metrics is
    # made here, in the first scrape.
    instrumentation = Instrumentation(
        producing=(LEDGER_EVENTS_TOPIC,), consuming=(ACCOUNT_EVENTS_TOPIC,)
    )
    application.state.instrumentation = instrumentation
    application.state.posting_metrics = PostingCounters(instrumentation)
    application.add_middleware(RequestMetricsMiddleware, instrumentation=instrumentation)
    application.add_middleware(RequestLoggingMiddleware)
    tracing = Tracing(
        SERVICE_NAME,
        endpoint=settings.otel_exporter_otlp_endpoint,
        version=settings.app_version,
        environment=settings.environment,
    )
    application.state.tracing = tracing
    # Outermost of all: the request's line is written inside its span.
    application.add_middleware(RequestTracingMiddleware, tracing=tracing)
    application.include_router(instrumentation_router)
    # Root-level probes (the container health check hits /health/live); the
    # same endpoints and every business router are exposed under /api/v1.
    application.include_router(health.router)
    application.include_router(api_router)
    register_exception_handlers(application)
    application.state.settings = settings
    return application


app = create_app()
