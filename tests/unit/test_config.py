"""Config fail-fast rules — no database needed."""

import pytest
from pydantic import ValidationError

from app.infrastructure.config import Settings

_VALID = {
    "ledger_db_password": "irrelevant-for-unit-tests",
    "service_token": "a-strong-service-token-0123456789abcdef",
}


def test_accepts_valid_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # Another suite's conftest may point the environment at its scratch
    # database; the defaults under test must not depend on that.
    monkeypatch.delenv("LEDGER_DB_NAME", raising=False)
    settings = Settings(**_VALID)
    assert settings.ledger_db_name == "ledger_db"
    assert settings.debug is False  # safe default (audit finding C1 lesson)


def test_rejects_short_service_token() -> None:
    with pytest.raises(ValidationError, match="at least 32"):
        Settings(**{**_VALID, "service_token": "short-token"})


def test_rejects_example_service_token() -> None:
    with pytest.raises(ValidationError, match="publicly known example"):
        Settings(
            **{
                **_VALID,
                "service_token": "changeme-use-a-long-random-service-token",
            }
        )


def test_rejects_debug_in_production() -> None:
    with pytest.raises(ValidationError, match="debug=True is rejected"):
        Settings(**{**_VALID, "environment": "production", "debug": True})
