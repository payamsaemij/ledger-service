from collections.abc import Generator

from fastapi import Request
from sqlalchemy.orm import Session

from app.infrastructure.config import Settings


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_session(request: Request) -> Generator[Session]:
    session = request.app.state.session_factory()
    try:
        yield session
    finally:
        session.close()
