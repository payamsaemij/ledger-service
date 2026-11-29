from sqlalchemy import URL, Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.infrastructure.config import Settings

#: Seconds to wait for a connection before giving up on one. Without a
#: limit, a database that is silent rather than refused holds every request
#: for as long as the operating system holds a TCP connect — minutes.
CONNECT_TIMEOUT_SECONDS = 5
#: How long a statement may run, and how long it may wait for a lock. Every
#: transaction of the ledger is short; past these something is wrong, and a
#: request that waits forever takes its worker with it. They also bound how
#: long a request of this service can still be at work after a caller has
#: given up waiting for it.
STATEMENT_TIMEOUT_SECONDS = 30
LOCK_TIMEOUT_SECONDS = 10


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
        connect_args={
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "options": (
                f"-c statement_timeout={STATEMENT_TIMEOUT_SECONDS * 1000}"
                f" -c lock_timeout={LOCK_TIMEOUT_SECONDS * 1000}"
            ),
        },
        # What a failed statement carried never reaches a log: a statement's
        # parameters are account numbers, amounts and ids. The error itself
        # — which constraint, which connection — is still said in full.
        hide_parameters=True,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(
        bind=engine,
        expire_on_commit=False,
        autoflush=False,
    )
