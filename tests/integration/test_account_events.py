"""The account-events handler against real PostgreSQL.

The unit tests prove the handler's logic against in-memory fakes; these
prove the same behaviour survives the database: an event's effect, its
inbox row and what the ledger announces are committed together, a
redelivered or contradictory event leaves nothing behind, and a status
event that arrived too early waits and is applied by the opening.
"""

import json
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.exceptions import ConflictingAccountEventError
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from tests.support.database import count
from tests.support.events import (
    ALICES_NUMBER,
    CAROLS_NUMBER,
    account_opened,
    account_status_changed,
    at,
    on_the_wire,
)
from tests.support.ledger import irr

HANDLER = "ledger.account-lifecycle"


def _handler(session_factory) -> AccountLifecycleHandler:
    return AccountLifecycleHandler(lambda: SqlAlchemyUnitOfWork(session_factory))


def _deliver(handler, message: dict) -> None:
    handler.handle(json.loads(on_the_wire(message)))


def _row(engine, statement: str, params: dict) -> tuple:
    with engine.connect() as connection:
        return tuple(connection.execute(text(statement), params).one())


def _account_row(engine, number: str = ALICES_NUMBER) -> tuple:
    return _row(
        engine,
        "SELECT status, status_changed_at, bank_account_id, control_code, balance"
        " FROM ledger_accounts WHERE reference = :reference",
        {"reference": number},
    )


def _counts(engine) -> tuple[int, int, int]:
    return (
        count(engine, "ledger_accounts"),
        count(engine, "outbox_events"),
        count(engine, "processed_events"),
    )


class TestAnAccountIsOpened:
    def test_its_effect_its_memory_and_its_announcement_are_written_together(
        self, session_factory, engine
    ):
        bank_account = uuid4()
        message = account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0))

        _deliver(_handler(session_factory), message)

        assert _account_row(engine) == ("PENDING_ACTIVATION", at(0), bank_account, "2100", 0)
        assert _row(
            engine,
            "SELECT handler_name, note FROM processed_events WHERE event_id = :id",
            {"id": message["event_id"]},
        ) == (HANDLER, f"opened as {ALICES_NUMBER}")
        assert _row(
            engine,
            "SELECT event_type, aggregate_id, payload FROM outbox_events",
            {},
        ) == (
            "ledger.account.provisioned",
            bank_account,
            {
                "account_id": str(bank_account),
                "account_number": ALICES_NUMBER,
                "control_code": "2100",
            },
        )

    def test_a_redelivered_opening_changes_nothing_twice(self, session_factory, engine):
        bank_account = uuid4()
        message = account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0))
        handler = _handler(session_factory)
        _deliver(handler, message)
        before = _counts(engine)

        _deliver(handler, message)

        assert _counts(engine) == before == (1, 1, 1)

    def test_an_opening_the_ledger_cannot_act_on_is_reported_once(self, session_factory, engine):
        bank_account = uuid4()
        message = account_opened(bank_account, "not a number!", occurred_at=at(0))
        handler = _handler(session_factory)

        _deliver(handler, message)
        _deliver(handler, message)

        assert _counts(engine) == (0, 1, 1)
        assert _row(engine, "SELECT event_type, payload->>'reason' FROM outbox_events", {}) == (
            "ledger.account.provisioning_failed",
            _row(engine, "SELECT payload->>'reason' FROM outbox_events", {})[0],
        )
        assert "invalid account reference" in _row(
            engine, "SELECT payload->>'reason' FROM outbox_events", {}
        )[0]

    @pytest.mark.parametrize(
        ("number", "same_bank_account"),
        [(ALICES_NUMBER, False), (CAROLS_NUMBER, True)],
        ids=["same number, another bank account", "same bank account, another number"],
    )
    def test_an_opening_that_contradicts_the_ledger_leaves_nothing_behind(
        self, session_factory, engine, number, same_bank_account
    ):
        bank_account = uuid4()
        handler = _handler(session_factory)
        _deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))
        contradiction = account_opened(
            bank_account if same_bank_account else uuid4(), number, occurred_at=at(1)
        )

        with pytest.raises(ConflictingAccountEventError):
            _deliver(handler, contradiction)

        assert _counts(engine) == (1, 1, 1)

    def test_a_failure_in_the_middle_of_an_event_leaves_nothing_behind(
        self, session_factory, engine, caplog
    ):
        bank_account = uuid4()
        message = account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0))
        attempts = []

        def factory():
            uow = SqlAlchemyUnitOfWork(session_factory)
            commit = uow.commit

            def failing_once() -> None:
                if not attempts:
                    # The first attempt loses its connection at commit: nothing is
                    # committed, and leaving the with-block rolls the rest back.
                    attempts.append(1)
                    raise RuntimeError("database connection lost")
                commit()

            uow.commit = failing_once
            return uow

        with pytest.raises(RuntimeError, match="connection lost"):
            _deliver(AccountLifecycleHandler(factory), message)

        assert _counts(engine) == (0, 0, 0)
        _deliver(AccountLifecycleHandler(factory), message)
        assert _counts(engine) == (1, 1, 1)


class TestAStatusIsReported:
    def test_it_moves_the_account_and_announces_nothing(self, session_factory, engine):
        bank_account = uuid4()
        handler = _handler(session_factory)
        _deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))

        _deliver(
            handler,
            account_status_changed(
                bank_account, "ACTIVE", previous_status="PENDING_ACTIVATION", occurred_at=at(60)
            ),
        )

        assert _account_row(engine)[:2] == ("ACTIVE", at(60))
        assert _counts(engine) == (1, 1, 2)

    def test_a_report_older_than_the_last_change_does_not_move_the_account_back(
        self, session_factory, engine
    ):
        bank_account = uuid4()
        handler = _handler(session_factory)
        _deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))
        _deliver(
            handler,
            account_status_changed(
                bank_account, "FROZEN", previous_status="PENDING_ACTIVATION", occurred_at=at(30)
            ),
        )

        _deliver(
            handler,
            account_status_changed(
                bank_account, "ACTIVE", previous_status="PENDING_ACTIVATION", occurred_at=at(10)
            ),
        )

        assert _account_row(engine)[:2] == ("FROZEN", at(30))

    def test_a_close_with_funds_left_is_announced(self, session_factory, engine):
        bank_account = uuid4()
        handler = _handler(session_factory)
        _deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))
        with SqlAlchemyUnitOfWork(session_factory) as uow:
            reference = uow.accounts.reference_of_bank_account(bank_account)
            uow.accounts.save(replace(uow.accounts.get_locked({reference})[reference], balance=irr(100)))
            uow.commit()

        _deliver(
            handler,
            account_status_changed(
                bank_account, "CLOSED", previous_status="ACTIVE", occurred_at=at(60)
            ),
        )

        assert _account_row(engine)[0] == "CLOSING"
        assert _row(
            engine,
            "SELECT event_type, payload->>'balance' FROM outbox_events"
            " WHERE event_type = 'ledger.account.closing'",
            {},
        ) == ("ledger.account.closing", "100")


class TestAnEventArrivesTooEarly:
    def test_a_status_event_waits_and_is_applied_by_the_opening(self, session_factory, engine):
        bank_account = uuid4()
        handler = _handler(session_factory)
        activation = account_status_changed(
            bank_account, "ACTIVE", previous_status="PENDING_ACTIVATION", occurred_at=at(30)
        )

        _deliver(handler, activation)

        assert _row(
            engine,
            "SELECT applied_at, payload->>'new_status' FROM deferred_account_events",
            {},
        ) == (None, "ACTIVE")
        assert _counts(engine) == (0, 0, 1)

        _deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))

        assert _account_row(engine)[:2] == ("ACTIVE", at(30))
        applied_at, note = _row(
            engine,
            "SELECT applied_at, note FROM deferred_account_events WHERE event_id = :id",
            {"id": activation["event_id"]},
        )
        assert applied_at is not None and note == "PENDING_ACTIVATION -> ACTIVE"
        assert _counts(engine) == (1, 1, 2)

    def test_a_status_event_for_an_account_whose_opening_never_came_keeps_waiting(
        self, session_factory, engine
    ):
        _deliver(
            _handler(session_factory),
            account_status_changed(uuid4(), "ACTIVE", previous_status=None, occurred_at=at(30)),
        )

        assert _counts(engine) == (0, 0, 1)
        assert count(engine, "deferred_account_events") == 1
