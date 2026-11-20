from sqlalchemy import URL, Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.infrastructure.config import Settings


def build_db_url(settings: Settings) -> URL:
    return URL.create(
        "postgresql+psycopg",
        username=settings.ledger_db_user,
        password=settings.ledger_db_password,
        host=settings.ledger_db_host,
        port=settings.ledger_db_port,
        database=settings.ledger_db_name,
    )


def create_db_engine(settings: Settings) -> Engine:
    return create_engine(
        build_db_url(settings),
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(
        bind=engine,
        expire_on_commit=False,
        autoflush=False,
    )
