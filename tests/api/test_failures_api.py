"""What the ledger does when something of its own fails, through the real application.

The ledger is judged by what it does when something breaks: the caller gets
a clean answer, the books are left as they were, and what happened can be
found from one log line. Three failures are staged here — the database
away, the database failing inside a write, and a bug — and each is followed
to recovery.
"""

import logging
import socket
import time
import traceback
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import OperationalError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError as StatementFailed

from app.infrastructure.db.engine import (
    CONNECT_TIMEOUT_SECONDS,
    LOCK_TIMEOUT_SECONDS,
    STATEMENT_TIMEOUT_SECONDS,
    create_db_engine,
)
from app.infrastructure.db.repositories.posting_operation import (
    SqlAlchemyPostingOperationRepository,
)
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.infrastructure.http.correlation import current_request_id
from app.main import SERVICE_NAME, create_app
from tests.api.conftest import SUITE_SETTINGS
from tests.support.api import (
    ACCOUNTS,
    AUTH,
    METRICS,
    OPERATIONS,
    RESERVATIONS,
    TRANSFER,
    as_service,
)
from tests.support.database import balance, count
from tests.support.ledger import ALICE
from tests.support.logging import hearing, read
from tests.support.outages import the_database_goes_away
from tests.support.world import open_world

AWAY = {"detail": "the ledger's database is not answering; try again later"}
BUG = "a detail of the inside that nobody outside should read"
REQUEST_LINE = "app.presentation.middleware"


@pytest.fixture
def own_client():
    """The application on a lifespan of its own: what fails here is over when the test is."""
    settings = SUITE_SETTINGS.model_copy(update={"reservation_sweep_enabled": False})
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def _posted(client: TestClient):
    return client.post(OPERATIONS, json=TRANSFER, headers=as_service("transfer-service"))


def _requests(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The lines of the requests: what the logging middleware wrote."""
    return [record for record in caplog.records if record.name == REQUEST_LINE]


class TestTheDatabaseIsAway:
    def test_liveness_stays_up_and_readiness_says_why(self, own_client, caplog) -> None:
        """The process is healthy; it is the database that is not. A probe that
        fails is not quiet, unlike one that passes."""
        with the_database_goes_away(own_client):
            assert own_client.get("/health/live").json() == {"status": "alive"}

            for path in ("/health/ready", "/api/v1/health/ready"):
                response = own_client.get(path)

                assert (response.status_code, response.json()) == (
                    503,
                    {"status": "unavailable", "database": "down"},
                )
                # The probe's line, as any request's: its route, its status, an error —
                # and, for one that failed, what kept the database from answering.
                (line,) = [record for record in _requests(caplog) if record.route == path]
                assert (line.getMessage(), line.levelno, line.status) == (
                    "request failed",
                    logging.ERROR,
                    503,
                )
                assert isinstance(line.exc_info[1], StatementFailed)

    def test_a_request_that_needs_the_database_is_refused_with_one_answer(self, own_client) -> None:
        """Reads, writes and corrections alike: one status, one sentence, and the
        request id to quote. Nothing of the database is in it."""
        hold = {
            "operation_id": "held-1:place",
            "account_reference": str(ALICE),
            "amount": 100,
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
        calls = [
            ("GET", f"{ACCOUNTS}/{ALICE}", None),
            ("GET", f"{ACCOUNTS}/{ALICE}/statement", None),
            ("POST", OPERATIONS, TRANSFER),
            (
                "POST",
                f"{OPERATIONS}/transfer-42:execute/reverse",
                {"operation_id": "r1", "reason": "why"},
            ),
            ("POST", RESERVATIONS, hold),
            ("GET", f"{RESERVATIONS}/{uuid4()}", None),
        ]

        with the_database_goes_away(own_client):
            for method, path, body in calls:
                response = own_client.request(method, path, json=body, headers=AUTH)

                assert response.status_code == 503, (method, path, response.text)
                assert response.json() == AWAY
                assert len(response.headers["X-Request-ID"]) == 32

    def test_the_failure_is_logged_as_an_error(self, client, caplog) -> None:
        """On the session's own client here: what is logged is the point, and
        the request line is written as the answer passes back through."""
        with the_database_goes_away(client):
            client.get(f"{ACCOUNTS}/{ALICE}/balance", headers=AUTH)

        lines = [
            (record.levelno, record.getMessage(), record.status)
            for record in _requests(caplog)
        ]
        # The handler answered for the failure: the request's line says it failed, and why.
        assert lines == [(logging.ERROR, "request failed", 503)]

    def test_the_metrics_answer_from_what_the_service_remembers(self, own_client) -> None:
        """Nothing is computed for a scrape: it answers while the database is
        down, which is when somebody looks at it."""
        with the_database_goes_away(own_client):
            scrape = own_client.get(METRICS, headers=as_service("prometheus"))

        assert scrape.status_code == 200
        assert "ledger_db_pool_connections" in scrape.text

    def test_a_write_the_database_never_took_leaves_no_trace_and_can_be_sent_again(
        self, own_client, uow_factory, maintenance_engine
    ) -> None:
        open_world(uow_factory)

        with the_database_goes_away(own_client):
            refused = _posted(own_client)
        asked = own_client.get(f"{OPERATIONS}/{TRANSFER['operation_id']}", headers=AUTH)
        again = _posted(own_client)

        assert refused.status_code == 503
        assert asked.status_code == 404  # nothing is recorded under the id
        assert (again.status_code, again.json()["result"]) == (200, "POSTED")
        assert balance(maintenance_engine, ALICE) == 875  # once, not twice

    def test_what_the_database_said_is_in_the_requests_line_and_never_answered(
        self, own_client
    ) -> None:
        """The handler answers for the failure and leaves the error on the request:
        one line of the standard says which request it was, by route and by the
        id the caller was given, and what the database said — which names no
        row and no secret."""
        with hearing(SERVICE_NAME, current_request_id) as sink:
            with the_database_goes_away(own_client):
                response = own_client.get(f"{ACCOUNTS}/{ALICE}/balance", headers=AUTH)

        (line,) = [line for line in read(sink.getvalue()) if line["message"] == "request failed"]
        assert (line["level"], line["route"], line["status"]) == (
            "error",
            f"{ACCOUNTS}/{{account_reference}}/balance",
            503,
        )
        assert line["request_id"] == response.headers["X-Request-ID"]
        assert line["exception_type"] == "OperationalError"
        assert line["exception_message"].startswith("(psycopg.OperationalError) connection failed")
        assert "connection failed" not in response.text

    def test_a_database_that_is_silent_rather_than_refused_is_given_up_on(self) -> None:
        """A port that accepts the connection and never answers: the ledger does not
        wait for the operating system's minutes."""
        with socket.socket() as silent:
            silent.bind(("127.0.0.1", 0))
            silent.listen(1)
            settings = SUITE_SETTINGS.model_copy(update={"ledger_db_port": silent.getsockname()[1]})
            engine = create_db_engine(settings)
            try:
                started = time.monotonic()
                with pytest.raises(StatementFailed):
                    with engine.connect():
                        pass
            finally:
                engine.dispose()

        assert time.monotonic() - started < CONNECT_TIMEOUT_SECONDS + 3

    def test_what_a_failed_statement_carried_never_reaches_its_error(
        self, own_client, monkeypatch
    ) -> None:
        """The traceback an operator reads after a failed statement names the
        statement and the error — never the account it was about."""
        number = str(ALICE)

        def divide(self, operation) -> None:
            self._session.execute(
                text("SELECT 1 / 0 WHERE :account = 'nobody'"), {"account": number}
            )

        with monkeypatch.context() as patched:
            patched.setattr(SqlAlchemyPostingOperationRepository, "add", divide)
            with pytest.raises(Exception) as failed:
                own_client.post(OPERATIONS, json=TRANSFER, headers=AUTH)

        printed = "".join(traceback.format_exception(failed.value))
        assert "DivisionByZero" in printed and "SELECT 1 / 0" in printed
        assert number not in printed


class TestTheDatabaseFailsInsideAWrite:
    def test_nothing_is_kept_and_the_operation_id_is_still_free(
        self, own_client, uow_factory, maintenance_engine, monkeypatch
    ) -> None:
        """The connection is lost after the entry was written and before its
        operation record: the entry is not left behind on its own."""
        open_world(uow_factory)
        tables = ("journal_entries", "journal_lines", "posting_operations")
        before = [count(maintenance_engine, table) for table in tables]

        def lose_the_connection(self, operation) -> None:
            raise StatementFailed(
                "INSERT INTO posting_operations",
                {"operation_id": "never-written"},
                OperationalError("the connection was lost mid-statement"),
            )

        with monkeypatch.context() as patched:
            patched.setattr(SqlAlchemyPostingOperationRepository, "add", lose_the_connection)
            failed = own_client.post(OPERATIONS, json=TRANSFER, headers=AUTH)

        assert (failed.status_code, failed.json()) == (503, AWAY)
        assert [count(maintenance_engine, table) for table in tables] == before
        assert balance(maintenance_engine, ALICE) == 1_000
        asked = own_client.get(f"{OPERATIONS}/{TRANSFER['operation_id']}", headers=AUTH)
        assert asked.status_code == 404
        retried = own_client.post(OPERATIONS, json=TRANSFER, headers=AUTH)
        assert (retried.status_code, retried.json()["result"]) == (200, "POSTED")


class TestABugInsideTheService:
    def test_the_exception_goes_on_to_the_server_which_logs_it_with_its_traceback(
        self, own_client, monkeypatch
    ) -> None:
        def a_bug(self) -> None:
            raise RuntimeError(BUG)

        with monkeypatch.context() as patched:
            patched.setattr(SqlAlchemyUnitOfWork, "__enter__", a_bug)
            with pytest.raises(RuntimeError, match=BUG):
                own_client.post(OPERATIONS, json=TRANSFER, headers=AUTH)

    def test_the_caller_is_told_that_it_failed_and_nothing_else(self, caplog, monkeypatch) -> None:
        """The response says that it failed, and nothing else. The service writes
        the request's one line — as the exception passes the logging middleware
        — with what went wrong in it: the request id is what the two share."""
        settings = SUITE_SETTINGS.model_copy(update={"reservation_sweep_enabled": False})
        client = TestClient(create_app(settings), raise_server_exceptions=False)

        def a_bug(self) -> None:
            raise RuntimeError(BUG)

        with client, monkeypatch.context() as patched:
            patched.setattr(SqlAlchemyUnitOfWork, "__enter__", a_bug)
            response = client.post(
                OPERATIONS, json=TRANSFER, headers={**AUTH, "X-Request-ID": "trace-12345678"}
            )

        assert (response.status_code, response.json()) == (500, {"detail": "internal server error"})
        assert response.headers["X-Request-ID"] == "trace-12345678"
        written = _requests(caplog)
        assert [record.getMessage() for record in written] == ["request failed"]
        (line,) = written
        assert (line.levelno, line.route, line.status) == (logging.ERROR, OPERATIONS, 500)
        # What went wrong travels with the line, as the exception — and is
        # written as its type and its message; never in the answer.
        assert (line.exc_info[0], str(line.exc_info[1])) == (RuntimeError, BUG)
        assert BUG not in response.text


class TestAStatementThatRunsTooLong:
    def test_every_connection_gives_up_on_a_slow_statement_and_a_held_lock(
        self, maintenance_engine
    ) -> None:
        """Nothing of the ledger waits forever: a request that does takes its
        worker with it, and the caller with the worker."""
        with maintenance_engine.connect() as connection:
            limits = (
                connection.execute(text("SHOW statement_timeout")).scalar_one(),
                connection.execute(text("SHOW lock_timeout")).scalar_one(),
            )

        assert limits == (f"{STATEMENT_TIMEOUT_SECONDS}s", f"{LOCK_TIMEOUT_SECONDS}s")

    def test_it_is_cut_off_and_the_caller_is_told_to_try_again(
        self, own_client, uow_factory, maintenance_engine, monkeypatch
    ) -> None:
        """The limit is set short here, to the same effect as the service's:
        the statement is cancelled, the transaction does not complete, and
        nothing is recorded."""
        open_world(uow_factory)
        recorded = count(maintenance_engine, "posting_operations")  # the funding entry's own record

        def stall(self, operation) -> None:
            self._session.execute(text("SET statement_timeout = 100"))
            self._session.execute(text("SELECT pg_sleep(5)"))

        with monkeypatch.context() as patched:
            patched.setattr(SqlAlchemyPostingOperationRepository, "add", stall)
            started = time.monotonic()
            failed = own_client.post(OPERATIONS, json=TRANSFER, headers=AUTH)

        assert time.monotonic() - started < 4  # cut off, not slept out
        assert (failed.status_code, failed.json()) == (503, AWAY)
        assert count(maintenance_engine, "posting_operations") == recorded
        assert balance(maintenance_engine, ALICE) == 1_000
        retried = own_client.post(OPERATIONS, json=TRANSFER, headers=AUTH)
        assert (retried.status_code, retried.json()["result"]) == (200, "POSTED")
