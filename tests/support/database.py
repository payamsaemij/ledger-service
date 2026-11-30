"""Scratch PostgreSQL databases for the test suites that need real infrastructure.

Each suite (integration, API) gets its own scratch database — named after
the suite AND the process, so that two runs at the same time cannot touch
each other's — created through the banking-infra admin credentials,
migrated with ``alembic upgrade head`` and dropped when the run finishes.
The real ``ledger_db`` is never touched.

The database the application connects to is chosen by the ``LEDGER_DB_*``
environment variables, which win over the repo ``.env``. A suite therefore
points the process environment at ITS scratch database and then snapshots
``Settings`` immediately (``scratch_suite``). Fixtures only ever use that
snapshot, so a sibling suite's conftest — collected into the same pytest
process and rewriting the same variables — cannot redirect this suite.

Credentials read from the banking-infra ``.env`` stay in-process and are
never printed.

The suites also assert against the scratch database directly: ``balance``
reads one account's stored balance and ``count`` the rows of one table.
"""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Engine, text

from app.domain.ledger import AccountReference
from app.infrastructure.config import Settings

BANKING_INFRA_ENV_FILE = Path.home() / "Payam" / "Project" / "banking-infra" / ".env"
PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: Where the suites find PostgreSQL: the ledger's own address, as the
#: environment gives it (a CI service container publishes it on another
#: port), and banking-infra's loopback port by default.
PG_HOST = os.environ.get("LEDGER_DB_HOST") or "127.0.0.1"
PG_PORT = int(os.environ.get("LEDGER_DB_PORT") or 5432)
LEDGER_ROLE = "ledger_user"

#: Every table of the ledger, truncated together after each test (one
#: statement, so the foreign keys between them never interfere).
ALL_TABLES = (
    "ledger_accounts, journal_entries, journal_lines, posting_operations,"
    " reservations, reservation_status_history,"
    " outbox_events, processed_events, deferred_account_events, dead_letter_events"
)


def read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines into a plain dict; a missing file is an empty one."""
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#") or "=" not in entry:
            continue
        key, _, raw_value = entry.partition("=")
        values[key.strip()] = raw_value.strip().strip("'\"")
    return values


def _ledger_db_password(infra_env: dict[str, str]) -> str:
    """The ledger role's password: env var first, banking-infra .env second."""
    password = os.environ.get("LEDGER_DB_PASSWORD") or infra_env.get("LEDGER_DB_PASSWORD")
    if not password:
        raise RuntimeError(
            "no LEDGER_DB_PASSWORD available: set the environment variable "
            f"or provide the banking-infra .env ({BANKING_INFRA_ENV_FILE})"
        )
    return password


def _configured_db_name() -> str:
    """The real database name: repo ``.env`` first, the Settings default second."""
    return read_env_file(PROJECT_ROOT / ".env").get("LEDGER_DB_NAME") or "ledger_db"


def scratch_suite(
    test_db_env: str,
    default_name: str,
    *,
    extra_env: dict[str, str] | None = None,
) -> tuple[Settings, str]:
    """Point the process environment at a scratch database; snapshot ``Settings``.

    Returns the snapshot and the scratch database's name. Call it at the
    top of a suite's conftest, before anything builds a ``Settings``.
    """
    infra_env = read_env_file(BANKING_INFRA_ENV_FILE)  # absent in CI: env vars then
    # The process id makes the name this run's own: two test runs at the same
    # time (a terminal and an IDE) each get a database, so neither can drop
    # the other's from under it. A run that is killed outright leaves its
    # database behind; one that ends any other way drops it.
    test_db_name = os.environ.get(test_db_env) or f"{default_name}_{os.getpid()}"
    if not test_db_name.isidentifier():
        # The suite drops this database: refuse anything that is not identifier-safe.
        raise RuntimeError(f"{test_db_env} is not a safe scratch name: {test_db_name!r}")
    if test_db_name == _configured_db_name():
        raise RuntimeError(f"{test_db_env} must differ from the configured LEDGER_DB_NAME")

    os.environ["LEDGER_DB_HOST"] = PG_HOST
    os.environ["LEDGER_DB_PORT"] = str(PG_PORT)
    os.environ["LEDGER_DB_NAME"] = test_db_name
    os.environ["LEDGER_DB_USER"] = LEDGER_ROLE
    os.environ["LEDGER_DB_PASSWORD"] = _ledger_db_password(infra_env)
    # No test may join the service's own Kafka consumer group or publish on
    # its topic: the event workers stay off unless a test starts them itself.
    os.environ["EVENTS_ENABLED"] = "false"
    for key, value in (extra_env or {}).items():
        os.environ[key] = value
    return Settings(), test_db_name


def admin_connection(database: str) -> psycopg.Connection:
    """Autocommit admin connection (used only for CREATE/DROP DATABASE).

    Prefers the banking-infra admin credentials; a CI service container
    (where the app role itself is superuser) falls back to the configured
    ``LEDGER_DB_*`` ones.
    """
    infra_env = read_env_file(BANKING_INFRA_ENV_FILE)
    return psycopg.connect(
        host=PG_HOST,
        port=PG_PORT,
        dbname=database,
        user=infra_env.get("POSTGRES_USER") or os.environ.get("LEDGER_DB_USER", LEDGER_ROLE),
        password=infra_env.get("POSTGRES_PASSWORD")
        or _ledger_db_password(infra_env),
        autocommit=True,
    )


def create_scratch(name: str) -> None:
    with admin_connection("postgres") as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.execute(f'CREATE DATABASE "{name}" OWNER {LEDGER_ROLE}')


def drop_scratch(name: str) -> None:
    with admin_connection("postgres") as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def migrate(url: URL) -> None:
    """``alembic upgrade head`` against exactly ``url`` (never a re-read env)."""
    alembic_config = Config(str(PROJECT_ROOT / "alembic.ini"))
    alembic_config.attributes["db_url"] = url
    command.upgrade(alembic_config, "head")


def empty_all_tables(engine, database: str) -> None:
    """Leave every ledger table empty.

    TRUNCATE, not DELETE: the immutability triggers forbid DELETE on the
    journal and operation tables, and TRUNCATE does not fire row-level
    triggers — test isolation only, never an application path. Sessions
    idle-in-transaction on the scratch database are terminated first so a
    stale application connection can never block the TRUNCATE.
    """
    from sqlalchemy import text

    with engine.begin() as connection:
        connection.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE datname = :database AND pid <> pg_backend_pid()"
                " AND state = 'idle in transaction'"
            ),
            {"database": database},
        )
        connection.execute(text(f"TRUNCATE TABLE {ALL_TABLES} CASCADE"))


def balance(engine: Engine, reference: AccountReference) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text("SELECT balance FROM ledger_accounts WHERE reference = :reference"),
                {"reference": str(reference)},
            ).scalar_one()
        )


def count(engine: Engine, table: str) -> int:
    """Row count of one of the suite's tables (test isolation checks)."""
    # Only the suite's own tables may be named here: the count is unchecked SQL.
    if table not in {name.strip() for name in ALL_TABLES.split(",")}:
        raise ValueError(f"not a suite table: {table!r}")
    with engine.connect() as connection:
        return int(connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one())
