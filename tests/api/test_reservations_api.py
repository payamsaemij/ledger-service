"""The reservation API: placing, reading, capturing and releasing holds.

Every test goes through the real application (routers, the service-token
check, the use cases, the real unit of work on the scratch database). The
world starts empty and every account at zero; money only arrives through
the postings the test itself makes. A hold placed through the API lasts
an hour; a LAPSED hold is one placed (through the use case) two hours ago.
"""

import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.application.ledger.post_journal import (
    PostingVerdict,
    PostJournalCommand,
    PostJournalHandler,
)
from app.application.ledger.reservations import (
    ExpireReservationsHandler,
    ReserveFundsCommand,
    ReserveFundsHandler,
)
from app.domain.ledger import AccountReference, Direction, Money, OperationId
from app.domain.ledger.currency import Currency
from app.main import create_app
from tests.api.conftest import SUITE_SETTINGS
from tests.support.api import ACCOUNTS, AUTH, RESERVATIONS
from tests.support.ledger import ALICE, BOB, CASH, FEE, line, operation
from tests.support.world import open_world

IN_AN_HOUR = datetime.now(UTC) + timedelta(hours=1)


def _post(uow_factory, *lines):
    """Post through the same use case a real caller reaches."""
    return PostJournalHandler(uow_factory()).handle(PostJournalCommand(operation(), lines))


def _deposit(uow_factory, amount: int) -> None:
    _post(
        uow_factory, line(CASH, Direction.DEBIT, amount), line(ALICE, Direction.CREDIT, amount)
    )


def _place_directly(uow_factory, amount: int, *, now: datetime) -> str:
    """Place a hold through the use case at a chosen moment, and return its id.

    The API always places holds at the real now; this is how a test gets a
    hold that has since lapsed.
    """
    result = ReserveFundsHandler(uow_factory()).handle(
        ReserveFundsCommand(
            operation_id=OperationId(f"hold-{uuid4()}"),
            account=AccountReference(str(ALICE)),
            amount=Money(amount, Currency.IRR),
            expires_at=now + timedelta(hours=1),
        ),
        now=now,
    )
    return str(result.reservation.reservation_id)


def _sweep(uow_factory, now: datetime) -> None:
    """Run the expiry sweep by hand at ``now`` (the lifespan one waits for its interval)."""
    ExpireReservationsHandler(uow_factory).handle(now=now)


def _place(client, amount: int = 300_000, **overrides):
    body = {
        "operation_id": f"hold-{uuid4()}",
        "account_reference": str(ALICE),
        "amount": amount,
        "expires_at": IN_AN_HOUR.isoformat(),
        "reason": "card authorisation",
        "reference": "transfer-42",
    }
    return client.post(RESERVATIONS, json={**body, **overrides}, headers=AUTH)


def _capture_body(*lines: dict) -> dict:
    return {"lines": list(lines)}


def _debit(account, amount: int) -> dict:
    return {"account_reference": str(account), "direction": "DEBIT", "amount": amount}


def _credit(account, amount: int) -> dict:
    return {"account_reference": str(account), "direction": "CREDIT", "amount": amount}


def _balance(client, account=ALICE) -> dict:
    return client.get(f"{ACCOUNTS}/{account}/balance", headers=AUTH).json()


class TestAuthentication:
    @pytest.mark.parametrize(
        "call",
        [
            lambda c: c.post(RESERVATIONS, json={}),
            lambda c: c.get(f"{RESERVATIONS}/{uuid4()}"),
            lambda c: c.post(f"{RESERVATIONS}/{uuid4()}/capture", json={"lines": []}),
            lambda c: c.post(f"{RESERVATIONS}/{uuid4()}/release", json={"reason": "x"}),
        ],
    )
    def test_every_reservation_endpoint_refuses_a_call_without_the_token(self, client, call) -> None:
        response = call(client)

        assert response.status_code == 401
        assert response.json() == {"detail": "invalid or missing service token"}


class TestPlacingAHold:
    def test_a_new_hold_is_201_and_reserves_the_funds(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)

        response = _place(client, 300_000)

        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "ACTIVE"
        assert (body["account_reference"], body["amount"], body["currency"]) == (str(ALICE), 300_000, "IRR")
        assert body["operation_id"].startswith("hold-")
        assert (body["reason"], body["reference"]) == ("card authorisation", "transfer-42")
        assert body["ended_at"] is None and body["captured_amount"] is None
        assert body["expires_at"].endswith("Z") or body["expires_at"].endswith("+00:00")
        reported = _balance(client)
        assert (reported["balance"], reported["reserved"], reported["available_balance"]) == (
            1_000_000,
            300_000,
            700_000,
        )

    def test_a_repeated_request_answers_200_with_the_same_hold(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        operation_id = f"hold-{uuid4()}"
        first = _place(client, 300_000, operation_id=operation_id)

        again = _place(client, 300_000, operation_id=operation_id)

        assert (first.status_code, again.status_code) == (201, 200)
        assert again.json()["reservation_id"] == first.json()["reservation_id"]
        assert _balance(client)["reserved"] == 300_000  # held once

    def test_the_same_operation_with_another_request_is_409(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        operation_id = f"hold-{uuid4()}"
        _place(client, 300_000, operation_id=operation_id)

        response = _place(client, 400_000, operation_id=operation_id)

        assert response.status_code == 409
        assert "different request" in response.json()["detail"]

    def test_a_hold_beyond_the_available_balance_is_422(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)

        response = _place(client, 1_000_001)

        assert response.status_code == 422
        assert "available" in response.json()["detail"]
        assert _balance(client)["reserved"] == 0

    def test_held_money_is_not_available_to_a_posting(self, client, uow_factory) -> None:
        """What the balance endpoint reports is what a posting is checked against."""
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        _place(client, 800_000)

        verdict = _post(
            uow_factory,
            line(ALICE, Direction.DEBIT, 300_000),
            line(BOB, Direction.CREDIT, 300_000),
        )

        assert verdict.verdict is PostingVerdict.INSUFFICIENT_FUNDS

    @pytest.mark.parametrize(
        ("overrides", "where"),
        [
            ({"amount": 0}, "amount"),
            ({"amount": -5}, "amount"),
            ({"amount": 1.5}, "amount"),
            ({"operation_id": "has space"}, "operation_id"),
        ],
    )
    def test_requests_that_cannot_be_holds_are_422(
        self, client, uow_factory, overrides: dict, where: str
    ) -> None:
        """Rejected by request validation: the answer names the offending field."""
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)

        response = _place(client, **overrides)

        assert response.status_code == 422
        assert [item["loc"][-1] for item in response.json()["detail"]] == [where]

    def test_a_hold_that_would_already_be_over_is_422(self, client, uow_factory) -> None:
        """Well-formed, but refused by a rule of the ledger."""
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)

        response = _place(
            client, expires_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        )

        assert response.status_code == 422
        assert response.json() == {"detail": "a reservation must expire in the future"}
        assert _balance(client)["reserved"] == 0

    def test_an_expiry_without_a_time_zone_is_422(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)

        response = _place(client, expires_at="2027-01-01T12:00:00")

        assert response.status_code == 422
        assert "time zone" in response.json()["detail"][0]["msg"]

    def test_a_hold_on_an_unknown_account_is_404(self, client, uow_factory) -> None:
        open_world(uow_factory, {})

        response = _place(client, account_reference="990000000000000000")

        assert response.status_code == 404


class TestReadingAHold:
    def test_a_hold_can_be_read_by_its_id(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client).json()

        response = client.get(f"{RESERVATIONS}/{placed['reservation_id']}", headers=AUTH)

        assert response.status_code == 200
        assert response.json() == placed

    def test_an_unknown_hold_is_404(self, client) -> None:
        response = client.get(f"{RESERVATIONS}/{uuid4()}", headers=AUTH)

        assert response.status_code == 404

    def test_an_id_that_is_not_a_uuid_is_422(self, client) -> None:
        response = client.get(f"{RESERVATIONS}/not-a-uuid", headers=AUTH)

        assert response.status_code == 422


class TestCapturingAHold:
    def test_capture_posts_the_entry_and_ends_the_hold(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client, 125_000).json()

        response = client.post(
            f"{RESERVATIONS}/{placed['reservation_id']}/capture",
            json=_capture_body(_debit(ALICE, 125_000), _credit(BOB, 100_000), _credit(FEE, 25_000)),
            headers=AUTH,
        )

        assert response.status_code == 201
        body = response.json()
        assert (body["verdict"], body["replayed"]) == ("POSTED", False)
        reservation = body["reservation"]
        assert reservation["status"] == "CAPTURED"
        assert reservation["captured_amount"] == 125_000
        assert reservation["journal_entry_id"] is not None
        assert reservation["ended_at"] is not None
        reported = _balance(client)
        assert (reported["balance"], reported["reserved"], reported["available_balance"]) == (
            875_000,
            0,
            875_000,
        )
        assert _balance(client, BOB)["balance"] == 100_000
        assert _balance(client, FEE)["balance"] == 25_000

    def test_a_partial_capture_gives_the_rest_back(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client, 500_000).json()

        response = client.post(
            f"{RESERVATIONS}/{placed['reservation_id']}/capture",
            json=_capture_body(_debit(ALICE, 300_000), _credit(BOB, 300_000)),
            headers=AUTH,
        )

        assert response.status_code == 201
        assert response.json()["reservation"]["captured_amount"] == 300_000
        assert _balance(client)["available_balance"] == 700_000

    def test_a_capture_repeated_answers_200_with_the_first_outcome(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client, 125_000).json()
        url = f"{RESERVATIONS}/{placed['reservation_id']}/capture"
        entry = _capture_body(_debit(ALICE, 125_000), _credit(BOB, 125_000))
        first = client.post(url, json=entry, headers=AUTH)

        again = client.post(url, json=entry, headers=AUTH)

        assert (first.status_code, again.status_code) == (201, 200)
        assert again.json()["verdict"] == "DUPLICATE"
        assert again.json()["replayed"] is True
        assert again.json()["reservation"] == first.json()["reservation"]
        assert _balance(client)["balance"] == 875_000  # taken once

    def test_a_capture_taking_more_than_was_held_is_422(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client, 500_000).json()

        response = client.post(
            f"{RESERVATIONS}/{placed['reservation_id']}/capture",
            json=_capture_body(_debit(ALICE, 500_001), _credit(BOB, 500_001)),
            headers=AUTH,
        )

        assert response.status_code == 422
        assert "more than the 500000 held" in response.json()["detail"]
        assert _balance(client)["reserved"] == 500_000  # the hold is intact

    def test_a_released_hold_cannot_be_captured(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client, 500_000).json()
        client.post(f"{RESERVATIONS}/{placed['reservation_id']}/release", json={"reason": "cancelled"}, headers=AUTH)

        response = client.post(
            f"{RESERVATIONS}/{placed['reservation_id']}/capture",
            json=_capture_body(_debit(ALICE, 100), _credit(BOB, 100)),
            headers=AUTH,
        )

        assert response.status_code == 409
        assert "RELEASED" in response.json()["detail"]

    def test_an_unbalanced_capture_is_422_and_keeps_the_hold(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client, 500_000).json()

        response = client.post(
            f"{RESERVATIONS}/{placed['reservation_id']}/capture",
            json=_capture_body(_debit(ALICE, 100), _credit(BOB, 90)),
            headers=AUTH,
        )

        assert response.status_code == 422
        assert _balance(client)["reserved"] == 500_000

    def test_an_unknown_hold_cannot_be_captured(self, client, uow_factory) -> None:
        open_world(uow_factory, {})

        response = client.post(
            f"{RESERVATIONS}/{uuid4()}/capture",
            json=_capture_body(_debit(ALICE, 1), _credit(BOB, 1)),
            headers=AUTH,
        )

        assert response.status_code == 404


class TestReleasingAHold:
    def test_release_lifts_the_hold_and_moves_nothing(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client, 300_000).json()

        response = client.post(
            f"{RESERVATIONS}/{placed['reservation_id']}/release",
            json={"reason": "transfer cancelled"},
            headers=AUTH,
        )

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "RELEASED"
        assert body["ended_at"] is not None
        assert body["captured_amount"] is None and body["journal_entry_id"] is None
        reported = _balance(client)
        assert (reported["balance"], reported["reserved"]) == (1_000_000, 0)

    def test_releasing_twice_answers_200_again(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client).json()
        url = f"{RESERVATIONS}/{placed['reservation_id']}/release"
        client.post(url, json={"reason": "first"}, headers=AUTH)

        again = client.post(url, json={"reason": "retry"}, headers=AUTH)

        assert again.status_code == 200
        assert again.json()["status"] == "RELEASED"

    def test_a_captured_hold_cannot_be_released(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client, 300_000).json()
        client.post(
            f"{RESERVATIONS}/{placed['reservation_id']}/capture",
            json=_capture_body(_debit(ALICE, 300_000), _credit(BOB, 300_000)),
            headers=AUTH,
        )

        response = client.post(
            f"{RESERVATIONS}/{placed['reservation_id']}/release", json={"reason": "too late"}, headers=AUTH
        )

        assert response.status_code == 409
        assert "CAPTURED" in response.json()["detail"]
        assert _balance(client)["balance"] == 700_000  # what was taken stays taken

    def test_a_release_without_a_reason_is_422(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client).json()

        response = client.post(
            f"{RESERVATIONS}/{placed['reservation_id']}/release", json={"reason": ""}, headers=AUTH
        )

        assert response.status_code == 422

    def test_an_unknown_hold_cannot_be_released(self, client) -> None:
        response = client.post(
            f"{RESERVATIONS}/{uuid4()}/release", json={"reason": "nothing"}, headers=AUTH
        )

        assert response.status_code == 404


class TestExpiry:
    def test_the_sweep_ends_a_lapsed_hold_and_frees_its_funds(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client, 300_000).json()
        assert _balance(client)["available_balance"] == 700_000

        _sweep(uow_factory, IN_AN_HOUR)  # its time has passed

        read = client.get(f"{RESERVATIONS}/{placed['reservation_id']}", headers=AUTH).json()
        assert read["status"] == "EXPIRED"
        assert _balance(client)["available_balance"] == 1_000_000
        assert _balance(client)["balance"] == 1_000_000  # nothing moved

    def test_the_sweep_leaves_a_valid_hold_alone(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        placed = _place(client).json()

        _sweep(uow_factory, IN_AN_HOUR - timedelta(seconds=1))

        read = client.get(f"{RESERVATIONS}/{placed['reservation_id']}", headers=AUTH).json()
        assert read["status"] == "ACTIVE"
        assert _balance(client)["reserved"] == 300_000

    def test_a_lapsed_hold_cannot_be_captured(self, client, uow_factory) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        two_hours_ago = datetime.now(UTC) - timedelta(hours=2)
        placed = _place_directly(uow_factory, 300_000, now=two_hours_ago)
        # Nothing has ended it yet: a hold reserves its funds until some
        # transaction ends it, and so far there has been none.
        assert _balance(client)["reserved"] == 300_000

        response = client.post(
            f"{RESERVATIONS}/{placed}/capture",
            json=_capture_body(_debit(ALICE, 100), _credit(BOB, 100)),
            headers=AUTH,
        )

        assert response.status_code == 409
        assert "EXPIRED" in response.json()["detail"]
        assert _balance(client)["reserved"] == 0  # the refusal itself ended the hold
        assert _balance(client)["balance"] == 1_000_000  # and nothing moved


class TestTheServiceSweepsOnItsOwn:
    def test_the_running_service_ends_lapsed_holds_without_being_asked(
        self, uow_factory, maintenance_engine
    ) -> None:
        """The expiry sweep is part of the application's lifespan. Here the
        application runs with a sweep every fifth of a second instead of
        every thirty, so the test does not have to wait for it."""
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        quick = SUITE_SETTINGS.model_copy(update={"reservation_sweep_interval_seconds": 0.2})
        lapsed = _place_directly(
            uow_factory, 300_000, now=datetime.now(UTC) - timedelta(hours=2)
        )

        with TestClient(create_app(quick)) as quick_client:

            def status() -> str:
                response = quick_client.get(f"{RESERVATIONS}/{lapsed}", headers=AUTH)
                assert response.status_code == 200
                return response.json()["status"]

            assert status() == "ACTIVE"  # lapsed, but nothing has ended it yet
            deadline = time.monotonic() + 10
            while status() != "EXPIRED":
                assert time.monotonic() < deadline, "the sweep never ended the lapsed hold"
                time.sleep(0.1)



class TestASuspendedAccount:
    def test_a_suspended_account_takes_no_new_holds(self, uow_factory, client) -> None:
        open_world(uow_factory, {})
        _deposit(uow_factory, 1_000_000)
        with uow_factory() as uow:
            account = uow.accounts.get_locked({ALICE})[ALICE]
            uow.accounts.save(account.suspend())
            uow.commit()

        response = _place(client)

        assert response.status_code == 422
        assert "SUSPENDED" in response.json()["detail"]
        reported = _balance(client)
        assert (reported["status"], reported["reserved"]) == ("SUSPENDED", 0)
