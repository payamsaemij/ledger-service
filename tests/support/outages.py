"""Staging the failures the ledger must survive: no database, no broker.

Nothing here stops a real PostgreSQL or Kafka. A test points the service at
an address nobody answers at, which is what an outage looks like from the
service: every connection is refused.
"""

import socket
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import URL, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.infrastructure.db.engine import create_session_factory


def closed_port() -> int:
    """A TCP port on the loopback that nobody is listening on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def unreachable_broker() -> str:
    """A bootstrap address no broker answers at."""
    return f"127.0.0.1:{closed_port()}"


def a_session_factory_nobody_answers() -> sessionmaker[Session]:
    """A session factory on a database address that refuses every connection."""
    engine = create_engine(
        URL.create(
            "postgresql+psycopg",
            username="ledger_user",
            password="nothing",
            host="127.0.0.1",
            port=closed_port(),
            database="ledger_db",
        ),
        pool_pre_ping=True,
        connect_args={"connect_timeout": 2},
    )
    return create_session_factory(engine)


@contextmanager
def the_database_goes_away(client) -> Iterator[None]:
    """While this is open, no request of ``client`` finds a database.

    Only what a request asks for is cut off: the unit of work every request
    opens. What the application has held since its start-up keeps the
    connections it had, so this is an outage as a request sees it — not as
    the whole process does.
    """
    application = client.app
    reachable = application.state.session_factory
    application.state.session_factory = a_session_factory_nobody_answers()
    try:
        yield
    finally:
        application.state.session_factory = reachable
