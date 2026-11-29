"""The reconciliation API through the real application.

Every test goes through the real application against the scratch database,
and the request itself runs the reconciliation, so each test sees the
ledger exactly as it left it. A healthy ledger reports no rule broken; a
projection made to drift is reported under its rule; and rebuilding the
projections — the one repair the ledger makes — is seen to repair exactly
what drifted and nothing else.
"""

import pytest

from app.application.ledger.events.ports import Failure
from app.application.ledger.maintenance.reconcile import (
    AVAILABLE_FLOOR,
    BALANCE_PROJECTION,
    CHECKS,
    TRIAL_BALANCE,
)
from app.infrastructure.db.repositories.dead_letter_event import SqlAlchemyDeadLetterStore
from tests.support.api import ACCOUNTS, AUTH, RECONCILIATION
from tests.support.events import given_up_on
from tests.support.ledger import ALICE
from tests.support.schema import write
from tests.support.world import open_world

HEALTHY = [[check, 0, []] for check in CHECKS]


def _reconcile(client) -> dict:
    response = client.get(RECONCILIATION, headers=AUTH)
    assert response.status_code == 200
    return response.json()


def _drift(engine) -> None:
    """A stored balance the journal never produced: the corruption a rebuild exists for."""
    write(
        engine, "UPDATE ledger_accounts SET balance = 500 WHERE reference = :r", {"r": str(ALICE)}
    )


def _broken(body: dict) -> list:
    return [
        [check["check"], check["violations"], check["examples"]]
        for check in body["checks"]
        if check["violations"]
    ]


class TestAuthentication:
    @pytest.mark.parametrize(
        "call",
        [lambda c: c.get(RECONCILIATION), lambda c: c.post(f"{RECONCILIATION}/rebuild")],
        ids=["reading the report", "rebuilding the projections"],
    )
    def test_it_refuses_a_call_without_the_token(self, client, uow_factory, call) -> None:
        open_world(uow_factory)

        response = call(client)

        assert response.status_code == 401
        assert response.json() == {"detail": "invalid or missing service token"}


class TestTheReport:
    def test_a_healthy_ledger_reports_no_rule_broken(self, client, uow_factory) -> None:
        open_world(uow_factory)

        body = _reconcile(client)

        assert body["consistent"] is True
        assert [[c["check"], c["violations"], c["examples"]] for c in body["checks"]] == HEALTHY
        assert body["counts"] == {
            "accounts": 7,  # two customers and the ledger's own five
            "journal_entries": 1,  # the funding entry
            "journal_lines": 2,
            "posting_operations": {"POSTED": 1},
            "reservations": {},
            "dead_letters_replayed": 0,
            "outbox_published_after_retry": 0,
        }
        assert body["backlogs"] == {
            "outbox_pending": 0,
            "outbox_pending_since": None,
            "outbox_abandoned": 0,
            "dead_letters_waiting": {},
            "dead_letters_waiting_since": None,
            "deferred_waiting": 0,
            "deferred_waiting_since": None,
        }
        assert body["in_transit"] == {"balance": 0, "transfers": 0}
        assert body["took_ms"] >= 0
        assert body["started_at"].endswith("Z")

    def test_a_drifted_balance_is_reported_under_its_rule_and_the_ledger_is_called_inconsistent(
        self, client, uow_factory, maintenance_engine
    ) -> None:
        open_world(uow_factory)
        _drift(maintenance_engine)

        body = _reconcile(client)

        assert body["consistent"] is False
        assert _broken(body) == [
            [BALANCE_PROJECTION, 1, [str(ALICE)]],
            [TRIAL_BALANCE, 1, ["IRR: 500"]],
        ]
        assert _balance(client) == 500  # reporting changes nothing

    def test_what_waits_is_listed_beside_the_rules_without_breaking_them(
        self, client, uow_factory, session_factory
    ) -> None:
        open_world(uow_factory)
        SqlAlchemyDeadLetterStore(session_factory).record(
            given_up_on("not json", failure=Failure.UNPROCESSABLE, reason="why")
        )

        body = _reconcile(client)

        assert body["consistent"] is True
        assert body["backlogs"]["dead_letters_waiting"] == {"UNPROCESSABLE": 1}
        assert body["backlogs"]["dead_letters_waiting_since"] is not None


class TestRebuildingTheProjections:
    def test_it_repairs_what_drifted_and_shows_how_the_ledger_stands_afterwards(
        self, client, uow_factory, maintenance_engine
    ) -> None:
        open_world(uow_factory)
        _drift(maintenance_engine)
        assert _reconcile(client)["consistent"] is False  # what the service remembers before

        response = client.post(f"{RECONCILIATION}/rebuild", headers=AUTH)

        assert response.status_code == 200
        body = response.json()
        assert body["repaired"] == [{"account": str(ALICE), "balance": 1_000, "reserved": 0}]
        assert body["reconciliation"]["consistent"] is True
        assert _balance(client) == 1_000

    def test_nothing_to_repair_repairs_nothing(self, client, uow_factory) -> None:
        open_world(uow_factory)

        response = client.post(f"{RECONCILIATION}/rebuild", headers=AUTH)

        assert response.status_code == 200
        body = response.json()
        assert (body["repaired"], body["reconciliation"]["consistent"]) == ([], True)

    def test_where_the_journal_itself_puts_an_account_below_its_floor_the_rebuild_refuses(
        self, client, uow_factory, maintenance_engine
    ) -> None:
        """The journal says 1,000, the account demands 1,500: not a projection to repair."""
        open_world(uow_factory)
        write(
            maintenance_engine,
            "UPDATE ledger_accounts SET balance = 2000, min_balance = 1500 WHERE reference = :r",
            {"r": str(ALICE)},
        )

        response = client.post(f"{RECONCILIATION}/rebuild", headers=AUTH)

        assert response.status_code == 422
        assert "below its floor" in response.json()["detail"]
        assert _balance(client) == 2000  # left exactly as it was: for a person to look into

    def test_its_refusals_do_not_hide_the_other_rules(
        self, client, uow_factory, maintenance_engine
    ) -> None:
        """The rest of the ledger is still reported beside a floor the rebuild will not write."""
        open_world(uow_factory)
        write(
            maintenance_engine,
            "UPDATE ledger_accounts SET balance = 2000, min_balance = 1500 WHERE reference = :r",
            {"r": str(ALICE)},
        )

        body = _reconcile(client)

        assert _broken(body) == [
            [BALANCE_PROJECTION, 1, [str(ALICE)]],
            [AVAILABLE_FLOOR, 1, [str(ALICE)]],
            [TRIAL_BALANCE, 1, ["IRR: -1000"]],
        ]


def _balance(client) -> int:
    return client.get(f"{ACCOUNTS}/{ALICE}/balance", headers=AUTH).json()["balance"]


class TestTheDocumentedContract:
    def test_the_api_document_describes_the_reconciliation(self, client) -> None:
        document = client.get("/openapi.json").json()

        report = document["paths"][RECONCILIATION]["get"]
        rebuild = document["paths"][f"{RECONCILIATION}/rebuild"]["post"]
        assert report["tags"] == rebuild["tags"] == ["reconciliation"]
        properties = document["components"]["schemas"]["ReconciliationRead"]["properties"]
        assert set(properties) == {
            "started_at",
            "took_ms",
            "consistent",
            "counts",
            "checks",
            "backlogs",
            "in_transit",
        }
        finding = document["components"]["schemas"]["FindingRead"]["properties"]
        assert set(finding) == {"check", "violations", "examples"}
