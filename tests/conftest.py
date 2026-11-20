"""Shared fixtures. API tests need the real ledger_db (the app lifespan
connects on startup); they skip cleanly when the database is unreachable,
mirroring the platform's "skip without live infra" convention.

Settings come from the developer's .env (or CI-injected env vars) — this
conftest deliberately does NOT set env-var fallbacks: a pydantic-settings
env var always overrides .env, so a dummy here would poison every test.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app.infrastructure.config import Settings
from app.infrastructure.db.engine import build_db_url
from app.main import create_app


@pytest.fixture(scope="session")
def settings() -> Settings:
    return Settings()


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
