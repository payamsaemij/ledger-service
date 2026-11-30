"""The ledger's read API: authentication, status codes and response shapes.

Every test goes through the real application: routers, the authentication of
the calling service, the use cases and the real unit of work on the scratch
database. Who may call what is ``tests/api/test_authorization_api.py``.
"""

import pytest

from app.application.ledger.post_journal import PostJournalCommand, PostJournalHandler
from app.domain.ledger import Direction
from tests.support.api import ACCOUNTS as API
from tests.support.api import AUTH, TOKENS, as_service
from tests.support.database import balance
from tests.support.ledger import ALICE, BOB, CASH, line, operation
from tests.support.world import open_world


def _post(uow_factory, *lines) -> None:
    PostJournalHandler(uow_factory()).handle(PostJournalCommand(operation(), lines))


def _deposit(uow_factory, amount: int) -> None:
    _post(
        uow_factory, line(CASH, Direction.DEBIT, amount), line(ALICE, Direction.CREDIT, amount)
    )


def _withdraw(uow_factory, amount: int) -> None:
    _post(
        uow_factory, line(ALICE, Direction.DEBIT, amount), line(CASH, Direction.CREDIT, amount)
    )


class TestAuthentication:
    @pytest.mark.parametrize("path", [f"{API}/{ALICE}", f"{API}/{ALICE}/balance", f"{API}/{ALICE}/statement"])
    def test_without_a_token_every_account_endpoint_is_refused(self, client, path):
        response = client.get(path)

        assert response.status_code == 401
        assert response.json() == {"detail": "invalid or missing service token"}

    def test_a_wrong_token_is_refused_with_the_same_answer(self, client):
        response = client.get(f"{API}/{ALICE}/balance", headers={"X-Service-Token": "wrong" * 8})

        assert response.status_code == 401
        assert response.json() == {"detail": "invalid or missing service token"}

    @pytest.mark.parametrize("service", sorted(TOKENS))
    def test_a_token_that_only_differs_in_its_last_character_is_refused(self, client, service):
        """Close to a service's secret is not the service's secret."""
        secret = TOKENS[service]
        forged = secret[:-1] + ("A" if secret[-1] != "A" else "B")

        response = client.get(f"{API}/{ALICE}/balance", headers={"X-Service-Token": forged})

        assert response.status_code == 401
        assert response.json() == {"detail": "invalid or missing service token"}

    @pytest.mark.parametrize("service", sorted(TOKENS))
    def test_no_service_secret_is_ever_echoed_back(self, client, uow_factory, service):
        open_world(uow_factory, {})
        secret = TOKENS[service]

        for headers in (as_service(service), AUTH, {}):
            for response in (
                client.get(f"{API}/{ALICE}/balance", headers=headers),
                client.get(f"{API}/{ALICE}", headers=headers),
                client.get("/openapi.json", headers=headers),
                client.get("/api/v1/health/ready", headers=headers),
            ):
                assert secret not in response.text


class TestStatusCodes:
    def test_an_unknown_account_is_404(self, client, uow_factory):
        open_world(uow_factory, {})

        response = client.get(f"{API}/990000000000000000/balance", headers=AUTH)

        assert response.status_code == 404
        assert "not provisioned" in response.json()["detail"]

    @pytest.mark.parametrize("reference", ["lowercase", "with%20space", "a" * 65, "-leading"])
    def test_a_reference_that_cannot_be_an_account_is_422(self, client, reference):
        response = client.get(f"{API}/{reference}/balance", headers=AUTH)

        assert response.status_code == 422
        assert "invalid account reference" in response.json()["detail"]

    def test_a_cursor_this_service_did_not_issue_is_422(self, client, uow_factory):
        open_world(uow_factory, {})

        response = client.get(f"{API}/{ALICE}/statement", params={"cursor": "garbage!!"}, headers=AUTH)

        assert response.status_code == 422
        assert "cursor" in response.json()["detail"]

    @pytest.mark.parametrize("limit", [0, -1, 101])
    def test_a_page_size_out_of_range_is_422(self, client, limit):
        response = client.get(f"{API}/{ALICE}/statement", params={"limit": limit}, headers=AUTH)

        assert response.status_code == 422  # request validation, before any lookup


class TestBalance:
    def test_reports_the_balance_in_minor_units(self, client, uow_factory):
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_500)
        _withdraw(uow_factory, 200)

        response = client.get(f"{API}/{ALICE}/balance", headers=AUTH)

        assert response.status_code == 200
        assert response.json() == {
            "account_reference": str(ALICE),
            "currency": "IRR",
            "balance": 1_300,
            "reserved": 0,  # nothing is held
            "available_balance": 1_300,
            "status": "ACTIVE",
        }

    def test_an_empty_account_has_a_zero_balance(self, client, uow_factory):
        open_world(uow_factory, {})

        response = client.get(f"{API}/{BOB}/balance", headers=AUTH)

        assert response.json()["balance"] == 0


class TestAccount:
    def test_reports_the_account_with_its_control_and_normal_balance(self, client, uow_factory):
        open_world(uow_factory, {})

        response = client.get(f"{API}/{ALICE}", headers=AUTH)

        assert response.status_code == 200
        body = response.json()
        assert body["account_reference"] == str(ALICE)
        assert body["control_code"] == "2100"  # customer deposits control
        assert body["normal_balance"] == "CREDIT"
        assert body["currency"] == "IRR"
        assert body["balance"] == 0 and body["available_balance"] == 0
        assert body["status"] == "ACTIVE"

    def test_the_ledger_own_accounts_are_readable_by_name(self, client, uow_factory):
        open_world(uow_factory, {})

        response = client.get(f"{API}/FEE-INCOME", headers=AUTH)

        assert response.status_code == 200
        assert response.json()["control_code"] == "4100"


class TestStatement:
    def test_an_account_without_lines_has_an_empty_statement(self, client, uow_factory):
        open_world(uow_factory, {})

        response = client.get(f"{API}/{ALICE}/statement", headers=AUTH)

        assert response.status_code == 200
        assert response.json() == {
            "account_reference": str(ALICE),
            "currency": "IRR",
            "normal_balance": "CREDIT",
            "lines": [],
            "next_cursor": None,
            "opening_balance": None,
            "closing_balance": None,
        }

    def test_lines_come_newest_first_with_utc_times_and_running_balances(
        self, client, uow_factory
    ):
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000)
        _withdraw(uow_factory, 300)

        response = client.get(f"{API}/{ALICE}/statement", headers=AUTH)

        assert response.status_code == 200
        body = response.json()
        shown = [(row["direction"], row["amount"], row["balance_after"]) for row in body["lines"]]
        assert shown == [
            ("DEBIT", 300, 700),
            ("CREDIT", 1_000, 1_000),
        ]
        assert (body["opening_balance"], body["closing_balance"]) == (0, 700)
        assert body["next_cursor"] is None
        first = body["lines"][0]
        assert set(first) == {
            "entry_id", "line_no", "posted_at", "operation_id",
            "direction", "amount", "balance_after", "reverses_entry_id",
        }
        assert first["reverses_entry_id"] is None
        # UTC whatever the database server's time zone is (``Z`` = +00:00).
        assert first["posted_at"].endswith("Z") or first["posted_at"].endswith("+00:00")

    def test_pages_follow_the_cursor_and_add_up(self, client, uow_factory):
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000)
        for amount in (100, 200, 300, 400):
            _withdraw(uow_factory, amount)

        first = client.get(f"{API}/{ALICE}/statement", params={"limit": 2}, headers=AUTH).json()
        second = client.get(
            f"{API}/{ALICE}/statement",
            params={"limit": 2, "cursor": first["next_cursor"]},
            headers=AUTH,
        ).json()
        third = client.get(
            f"{API}/{ALICE}/statement",
            params={"limit": 2, "cursor": second["next_cursor"]},
            headers=AUTH,
        ).json()

        amounts = [row["amount"] for page in (first, second, third) for row in page["lines"]]
        assert amounts == [400, 300, 200, 100, 1_000]
        assert first["next_cursor"] and second["next_cursor"]
        assert third["next_cursor"] is None
        # Walking backwards, each page opens where the next one closes.
        assert first["opening_balance"] == second["closing_balance"]
        assert second["opening_balance"] == third["closing_balance"]

    def test_a_page_whose_oldest_entry_is_cut_off_reports_no_opening_balance(
        self, client, uow_factory
    ):
        open_world(uow_factory, {})
        _post(
            uow_factory,
            line(CASH, Direction.DEBIT, 200),
            line(ALICE, Direction.DEBIT, 500),
            line(ALICE, Direction.CREDIT, 600),
            line(BOB, Direction.CREDIT, 100),
        )

        response = client.get(f"{API}/{ALICE}/statement", params={"limit": 1}, headers=AUTH)

        assert response.status_code == 200
        body = response.json()
        assert body["lines"][0]["amount"] == 600
        assert body["closing_balance"] == 100
        assert body["opening_balance"] is None  # the entry continues on the next page
        assert body["next_cursor"] is not None

    def test_the_api_balance_agrees_with_the_statement(self, client, uow_factory, maintenance_engine):
        open_world(uow_factory, {})
        _deposit(uow_factory, 2_500)
        _withdraw(uow_factory, 400)

        statement = client.get(f"{API}/{ALICE}/statement", headers=AUTH).json()
        reported = client.get(f"{API}/{ALICE}/balance", headers=AUTH).json()

        assert statement["closing_balance"] == reported["balance"] == balance(maintenance_engine, ALICE)


class TestRequestTracing:
    def test_the_request_id_travels_with_the_answer(self, client, uow_factory):
        open_world(uow_factory, {})

        response = client.get(f"{API}/{ALICE}/balance", headers={**AUTH, "X-Request-ID": "trace-abcdef12"})

        assert response.headers["X-Request-ID"] == "trace-abcdef12"
