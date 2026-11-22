"""Integration-suite bootstrap: a scratch PostgreSQL database per run.

Reads ``LEDGER_TEST_DB`` (default ``ledger_db_test``), creates that database
via the banking-infra admin credentials (``CREATE DATABASE ... OWNER
ledger_user``), migrates it with ``alembic upgrade head`` and drops it again
when the suite finishes. The five ``LEDGER_DB_*`` variables are set in
``os.environ`` before ``Settings`` is next built (environment variables win
over the repo ``.env``), so the engine and the unit of work resolve to the
scratch database, never the real ``ledger_db``. Database settings are then
snapshotted once at import (``SUITE_SETTINGS`` / ``SUITE_DB_URL``) and reused
by every fixture, so a sibling suite's conftest collected into the same
pytest process cannot redirect this suite by rewriting the environment.
Credentials read from the banking-infra ``.env`` stay in-process and are
never printed.
"""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest

BANKING_INFRA_ENV_FILE = Path.home() / "Payam" / "Project" / "banking-infra" / ".env"
PROJECT_ROOT = Path(__file__).resolve().parents[2]

PG_HOST = "127.0.0.1"
PG_PORT = 5432
LEDGER_ROLE = "ledger_user"

# All four tables, truncated together after every test (one statement, so
# the foreign keys between them never interfere).
_ALL_TABLES = "ledger_accounts, journal_entries, journal_lines, posting_operations"


def _read_banking_infra_env() -> dict[str, str]:
    """Parse the infra ``.env`` (KEY=VALUE lines) into a plain dict.

    The file is OPTIONAL: absent means a machine without banking-infra
    (CI) — credentials then come from the environment.
    """
    if not BANKING_INFRA_ENV_FILE.is_file():
        return {}
    values: dict[str, str] = {}
    for line in BANKING_INFRA_ENV_FILE.read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#") or "=" not in entry:
            continue
        key, _, raw_value = entry.partition("=")
        values[key.strip()] = raw_value.strip().strip("'\"")
    return values


# Absent in CI (credentials come from the environment there instead).
_BANKING_INFRA_ENV = _read_banking_infra_env()


def _admin_connection(database: str) -> psycopg.Connection:
    """Autocommit admin connection (used only for CREATE/DROP DATABASE).

    Prefers the banking-infra admin credentials; a CI service container
    (where the app role itself is superuser) falls back to the configured
    ``LEDGER_DB_*`` ones.
    """
    user = _BANKING_INFRA_ENV.get("POSTGRES_USER") or os.environ.get(
        "LEDGER_DB_USER", LEDGER_ROLE
    )
    password = _BANKING_INFRA_ENV.get("POSTGRES_PASSWORD") or _ledger_db_password()
    return psycopg.connect(
        host=PG_HOST,
        port=PG_PORT,
        dbname=database,
        user=user,
        password=password,
        autocommit=True,
    )


def _ledger_db_password() -> str:
    """The ledger role's password: env var first, banking-infra .env second."""
    password = os.environ.get("LEDGER_DB_PASSWORD") or _BANKING_INFRA_ENV.get(
        "LEDGER_DB_PASSWORD"
    )
    if not password:
        raise RuntimeError(
            "no LEDGER_DB_PASSWORD available: set the environment variable "
            f"or provide the banking-infra .env ({BANKING_INFRA_ENV_FILE})"
        )
    return password


def _configured_db_name() -> str:
    """The real database name: repo ``.env`` first, the Settings default second."""
    env_file = PROJECT_ROOT / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            entry = line.strip()
            if entry.startswith("LEDGER_DB_NAME="):
                value = entry.partition("=")[2].strip().strip("'\"")
                if value:
                    return value
    return "ledger_db"


TEST_DB_NAME = os.environ.get("LEDGER_TEST_DB", "ledger_db_test")
if not TEST_DB_NAME.isidentifier():
    # The suite drops this database: refuse anything that is not identifier-safe.
    raise RuntimeError(f"LEDGER_TEST_DB is not a safe scratch name: {TEST_DB_NAME!r}")
if TEST_DB_NAME == _configured_db_name():
    # Guards against pointing the suite at the real configured database.
    raise RuntimeError("LEDGER_TEST_DB must differ from the configured LEDGER_DB_NAME")

os.environ["LEDGER_DB_HOST"] = PG_HOST
os.environ["LEDGER_DB_PORT"] = str(PG_PORT)
os.environ["LEDGER_DB_NAME"] = TEST_DB_NAME
os.environ["LEDGER_DB_USER"] = LEDGER_ROLE
os.environ["LEDGER_DB_PASSWORD"] = _ledger_db_password()

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy import Engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.infrastructure.config import Settings  # noqa: E402
from app.infrastructure.db.engine import (  # noqa: E402
    build_db_url,
    create_db_engine,
    create_session_factory,
)
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork  # noqa: E402

# Snapshot resolved NOW, at conftest import: fixtures below never re-read
# os.environ, so nothing can redirect this suite's engine or migrations.
SUITE_SETTINGS = Settings()
SUITE_DB_URL = build_db_url(SUITE_SETTINGS)


@pytest.fixture(scope="session")
def scratch_database():
    """Create, migrate (alembic upgrade head) and finally drop the scratch DB."""
    with _admin_connection("postgres") as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}" WITH (FORCE)')
        admin.execute(f'CREATE DATABASE "{TEST_DB_NAME}" OWNER {LEDGER_ROLE}')

    # The migration targets the URL snapshotted at conftest import (passed
    # explicitly to env.py), so it runs exactly where the tests will.
    alembic_config = Config(str(PROJECT_ROOT / "alembic.ini"))
    alembic_config.attributes["db_url"] = SUITE_DB_URL
    command.upgrade(alembic_config, "head")

    yield TEST_DB_NAME

    with _admin_connection("postgres") as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}" WITH (FORCE)')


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
    """Leave every table empty after each test.

    TRUNCATE, not DELETE: the immutability triggers forbid DELETE on the
    journal and operation tables, and TRUNCATE does not fire row-level
    triggers — test isolation only, never an application path. Sessions
    idle-in-transaction on the scratch database are terminated first so a
    stale application connection can never block the TRUNCATE.
    """
    yield
    with engine.begin() as connection:
        connection.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE datname = :database AND pid <> pg_backend_pid()"
                " AND state = 'idle in transaction'"
            ),
            {"database": TEST_DB_NAME},
        )
        connection.execute(text(f"TRUNCATE TABLE {_ALL_TABLES} CASCADE"))
