"""API-suite bootstrap: the real application against a scratch database.

The application object is exercised through ``TestClient`` exactly as
deployed (real lifespan, real routers, real unit of work, real service
token check) against this suite's own scratch database, created, migrated
and dropped by ``tests.support.database``.

After each test every table is emptied and the ledger's own accounts are
opened again, as the application opens them when it starts: each test then
begins from what a started service leaves behind, whichever test ran
before it.

The services the app authenticates are test-only credentials injected
through the environment (``SERVICE_TOKENS``) before ``Settings`` is
snapshotted; tests send a service's secret in the ``X-Service-Token``
header. ``tests.support.api`` holds them, what each service may do, and the
paths.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.application.ledger.maintenance.provision_own_accounts import (
    ProvisionOwnAccountsHandler,
)
from app.infrastructure.db.engine import build_db_url, create_db_engine, create_session_factory
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.main import create_app
from tests.support.api import SERVICE_TOKENS
from tests.support.database import (
    create_scratch,
    drop_scratch,
    empty_all_tables,
    migrate,
    scratch_suite,
)

SUITE_SETTINGS, TEST_DB_NAME = scratch_suite(
    "LEDGER_TEST_DB_API",
    "ledger_db_test_api",
    extra_env={"SERVICE_TOKENS": SERVICE_TOKENS},
)
SUITE_DB_URL = build_db_url(SUITE_SETTINGS)


@pytest.fixture(scope="session")
def scratch_database():
    create_scratch(TEST_DB_NAME)
    migrate(SUITE_DB_URL)
    yield TEST_DB_NAME
    drop_scratch(TEST_DB_NAME)


@pytest.fixture(scope="session")
def maintenance_engine(scratch_database) -> Engine:
    """For seeding data and reading the database outside the application."""
    engine = create_db_engine(SUITE_SETTINGS)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def session_factory(maintenance_engine) -> sessionmaker[Session]:
    return create_session_factory(maintenance_engine)


@pytest.fixture(scope="session")
def client(scratch_database, maintenance_engine):
    """The application, with its lifespan running, on the scratch database."""
    with TestClient(create_app(SUITE_SETTINGS)) as test_client:
        yield test_client


@pytest.fixture
def uow_factory(session_factory):
    """A real unit of work on the scratch database, for seeding."""
    return lambda: SqlAlchemyUnitOfWork(session_factory)


@pytest.fixture(autouse=True)
def _clean_tables(maintenance_engine, uow_factory):
    yield
    empty_all_tables(maintenance_engine, TEST_DB_NAME)
    ProvisionOwnAccountsHandler(uow_factory()).handle()
