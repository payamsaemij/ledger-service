"""Integration-suite bootstrap: a scratch PostgreSQL database per run.

The shared mechanics (pointing the environment at the scratch database,
snapshotting ``Settings``, creating/migrating/dropping it) live in
``tests.support.database``; this file only names this suite's database
(``ledger_db_test``, suffixed with the process id) and exposes the
fixtures its tests use.
"""

from __future__ import annotations

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.infrastructure.config import Settings
from app.infrastructure.db.engine import build_db_url, create_db_engine, create_session_factory
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from tests.support.database import (
    create_scratch,
    drop_scratch,
    empty_all_tables,
    migrate,
    scratch_suite,
)

SUITE_SETTINGS, TEST_DB_NAME = scratch_suite("LEDGER_TEST_DB", "ledger_db_test")
SUITE_DB_URL = build_db_url(SUITE_SETTINGS)


@pytest.fixture(scope="session")
def scratch_database():
    """Create, migrate (alembic upgrade head) and finally drop the scratch DB."""
    create_scratch(TEST_DB_NAME)
    migrate(SUITE_DB_URL)
    yield TEST_DB_NAME
    drop_scratch(TEST_DB_NAME)


@pytest.fixture(scope="session")
def settings(scratch_database) -> Settings:
    return SUITE_SETTINGS


@pytest.fixture(scope="session")
def engine(settings, scratch_database) -> Engine:
    engine = create_db_engine(settings)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def session_factory(engine) -> sessionmaker[Session]:
    return create_session_factory(engine)


@pytest.fixture
def uow_factory(session_factory):
    """A fresh REAL unit of work per call."""
    return lambda: SqlAlchemyUnitOfWork(session_factory)


@pytest.fixture(autouse=True)
def _clean_tables(engine):
    yield
    empty_all_tables(engine, TEST_DB_NAME)
