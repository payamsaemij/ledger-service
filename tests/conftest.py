"""Shared fixtures. API tests need a reachable ledger database (the app
lifespan connects on startup); they skip cleanly when it is not, mirroring
the platform's "skip without live infra" convention.

Settings come from the developer's .env (or CI-injected env vars) — this
conftest deliberately does NOT set env-var fallbacks: a pydantic-settings
env var always overrides .env, so a dummy here would poison every test.
They are snapshotted at import: the integration suite's conftest rewrites
the LEDGER_DB_* environment for its scratch database, and the API tests
must keep targeting the database this process was configured with.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app.infrastructure.config import Settings
from app.infrastructure.db.engine import build_db_url
from app.main import create_app

# Resolved NOW, at import: this module loads before any sibling conftest
# gets the chance to rewrite the environment.
SUITE_SETTINGS = Settings()


@pytest.fixture(scope="session")
def settings() -> Settings:
    return SUITE_SETTINGS


@pytest.fixture(scope="session")
def client(settings: Settings):
    engine = create_engine(build_db_url(settings))
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"ledger database not reachable: {error}")
    finally:
        engine.dispose()

    with TestClient(create_app(settings)) as test_client:
        yield test_client
