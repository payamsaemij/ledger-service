"""Shared fixtures. API tests need the real ledger_db (the app lifespan
connects on startup); they skip cleanly when the database is unreachable,
mirroring the platform's "skip without live infra" convention."""

import os

import pytest

# Test defaults for required Settings BEFORE any app import.
os.environ.setdefault("LEDGER_DB_PASSWORD", "ledger-test-password")
os.environ.setdefault(
    "SERVICE_TOKEN", "unit-test-service-token-0123456789abcdef"
)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

from app.infrastructure.config import Settings  # noqa: E402
from app.infrastructure.db.engine import build_db_url  # noqa: E402
from app.main import create_app  # noqa: E402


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
