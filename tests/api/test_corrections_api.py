"""The operations API: reversing a posted entry through the real application.

Every test goes through the real application (routers, the service-token
check, the use case, the real unit of work on the scratch database). Alice
starts with 1,000 and every other account at zero; the entry the tests
reverse is Alice paying Bob 100 and a fee of 25, posted with the same use
case a posting request will reach.
"""

from uuid import UUID, uuid4

import pytest

from app.application.ledger.commands.post_adjustment import (
    PostAdjustmentCommand,
    PostAdjustmentHandler,
)
from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.posting import PostingResult
from app.domain.ledger import Direction
from app.domain.ledger.value_objects.operation_id import OPERATION_ID_PATTERN
from tests.support.api import ACCOUNTS, AUTH, OPERATIONS
from tests.support.ledger import ALICE, BOB, CASH, FEE, line, operation, transfer_lines
from tests.support.world import open_world

JUSTIFICATION = {"reason": "sent twice", "requested_by": "transfer-service"}
VERDICTS = {"POSTED", "DUPLICATE", "INSUFFICIENT_FUNDS", "ACCOUNT_INELIGIBLE"}


def _post(uow_factory, lines) -> PostingResult:
    return PostJournalHandler(uow_factory()).handle(PostJournalCommand(operation(), lines))


def _transfer(uow_factory) -> PostingResult:
    """The entry every test reverses: Alice pays Bob 100 and a fee of 25."""
    return _post(uow_factory, transfer_lines())


def _reverse(client, target: str, **overrides):
    body = {"operation_id": f"{uuid4()}:reverse", **JUSTIFICATION, **overrides}
    return client.post(f"{OPERATIONS}/{target}/reverse", json=body, headers=AUTH)


def _balance(client, account=ALICE) -> int:
    return client.get(f"{ACCOUNTS}/{account}/balance", headers=AUTH).json()["balance"]


def _correction_row(uow_factory, entry_id) -> tuple:
    """(reverses_entry_id, reason, requested_by) of one stored entry."""
    with uow_factory() as uow:
        entry = uow.journal.get(entry_id)
        uow.rollback()
    assert entry is not None
    return entry.reverses_entry_id, entry.reason, entry.requested_by


class TestAuthentication:
    def test_the_reverse_endpoint_refuses_a_call_without_the_token(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(uow_factory).operation_id
        body = {"operation_id": "transfer-42:reverse", **JUSTIFICATION}

        response = client.post(f"{OPERATIONS}/{target}/reverse", json=body)

        assert response.status_code == 401
        assert response.json() == {"detail": "invalid or missing service token"}


class TestReversingAPosting:
    def test_a_reversal_is_200_posted_and_puts_every_account_back(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(uow_factory)
        assert (_balance(client, ALICE), _balance(client, BOB), _balance(client, FEE)) == (875, 100, 25)

        response = _reverse(client, target.operation_id, operation_id="transfer-42:reverse")

        assert response.status_code == 200
        body = response.json()
        assert body == {
            "operation_id": "transfer-42:reverse",
            "result": "POSTED",
            "journal_entry_id": body["journal_entry_id"],
            "detail": None,
            "replayed": False,
        }
        assert body["result"] in VERDICTS
        assert (_balance(client, ALICE), _balance(client, BOB), _balance(client, FEE)) == (1_000, 0, 0)

    def test_the_reversal_names_the_entry_it_undoes_and_says_why(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(uow_factory)
        response = _reverse(client, target.operation_id, operation_id="transfer-42:reverse")

        reversal_id = UUID(response.json()["journal_entry_id"])

        assert _correction_row(uow_factory, reversal_id) == (
            target.journal_entry_id,
            "sent twice",
            "transfer-service",
        )
        assert _correction_row(uow_factory, target.journal_entry_id) == (None, None, None)  # untouched

    def test_the_statement_shows_the_reversal_against_the_entry_it_undoes(
        self, client, uow_factory
    ) -> None:
        open_world(uow_factory)
        target = _transfer(uow_factory)
        _reverse(client, target.operation_id)

        statement = client.get(f"{ACCOUNTS}/{ALICE}/statement", headers=AUTH).json()

        newest, undone = statement["lines"][0], statement["lines"][1]
        assert newest["reverses_entry_id"] == str(target.journal_entry_id)
        assert (newest["direction"], newest["amount"]) == ("CREDIT", 125)
        assert (undone["reverses_entry_id"], undone["direction"], undone["amount"]) == (None, "DEBIT", 125)
        assert (statement["opening_balance"], statement["closing_balance"]) == (0, 1_000)

    def test_a_retried_reversal_is_200_duplicate_and_moves_nothing_again(
        self, client, uow_factory
    ) -> None:
        open_world(uow_factory)
        target = _transfer(uow_factory)
        first = _reverse(client, target.operation_id, operation_id="transfer-42:reverse").json()

        second = _reverse(
            client, target.operation_id, operation_id="transfer-42:reverse", reason="typed again"
        )

        assert second.status_code == 200
        body = second.json()
        assert (body["result"], body["replayed"]) == ("DUPLICATE", True)
        assert body["journal_entry_id"] == first["journal_entry_id"]
        assert _balance(client, ALICE) == 1_000


class TestRefusals:
    def test_nothing_posted_under_the_operation_is_404(self, client, uow_factory) -> None:
        open_world(uow_factory)

        response = _reverse(client, "nope:1")

        assert response.status_code == 404
        assert response.json()["detail"] == "operation 'nope:1' is unknown: nothing was posted under it"

    def test_an_entry_is_reversed_at_most_once_and_409_says_by_whom(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(uow_factory)
        first = _reverse(client, target.operation_id, operation_id="transfer-42:reverse").json()

        second = _reverse(client, target.operation_id, operation_id="transfer-42:reverse-again")

        assert second.status_code == 409
        detail = second.json()["detail"]
        assert "is already reversed" in detail
        assert "'transfer-42:reverse'" in detail and first["journal_entry_id"] in detail
        assert _balance(client, ALICE) == 1_000

    def test_a_reversal_cannot_be_reversed(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(uow_factory)
        _reverse(client, target.operation_id, operation_id="transfer-42:reverse")

        response = _reverse(client, "transfer-42:reverse")

        assert response.status_code == 422
        assert "is itself a reversal" in response.json()["detail"]

    def test_an_adjusted_entry_is_not_reversed_until_its_adjustment_is(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(uow_factory)
        PostAdjustmentHandler(uow_factory()).handle(
            PostAdjustmentCommand(
                operation(),
                target.operation_id,
                (line(ALICE, Direction.CREDIT, 25), line(FEE, Direction.DEBIT, 25)),
                reason="the fee was waived",
                requested_by="back-office",
            )
        )
        assert _balance(client, ALICE) == 900

        response = _reverse(client, target.operation_id)

        assert response.status_code == 422
        assert "reverse them first" in response.json()["detail"]
        assert _balance(client, ALICE) == 900  # nothing moved

    def test_money_that_was_spent_cannot_be_taken_back(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(uow_factory)  # Bob received 100
        _post(uow_factory, (line(BOB, Direction.DEBIT, 90), line(FEE, Direction.CREDIT, 90)))

        response = _reverse(client, target.operation_id, operation_id="transfer-42:reverse")

        assert response.status_code == 200
        body = response.json()
        assert (body["result"], body["journal_entry_id"], body["replayed"]) == (
            "INSUFFICIENT_FUNDS",
            None,
            False,
        )
        assert body["detail"]
        assert _balance(client, BOB) == 10

        # Bob gets his money back: the entry is still reversible, under a NEW operation id.
        _post(uow_factory, (line(CASH, Direction.DEBIT, 90), line(BOB, Direction.CREDIT, 90)))
        retried = _reverse(client, target.operation_id, operation_id="transfer-42:reverse-2")

        assert retried.json()["result"] == "POSTED"
        assert (_balance(client, ALICE), _balance(client, BOB)) == (1_000, 0)

    def test_the_same_operation_id_for_another_entry_is_422_never_409(self, client, uow_factory) -> None:
        """The callers of this API read every 409 as "already done". A reused
        operation id is not that: it must not look like a duplicate."""
        open_world(uow_factory)
        first_target = _transfer(uow_factory)
        second_target = _post(
            uow_factory, (line(CASH, Direction.DEBIT, 10), line(ALICE, Direction.CREDIT, 10))
        )
        _reverse(client, first_target.operation_id, operation_id="transfer-42:reverse")

        response = _reverse(client, second_target.operation_id, operation_id="transfer-42:reverse")

        assert response.status_code == 422
        assert "different request" in response.json()["detail"]
        assert _balance(client, ALICE) == 1_010  # the deposit still stands

    @pytest.mark.parametrize(
        ("field", "blank", "refusal"),
        [
            ("reason", "   ", "must say why"),
            ("requested_by", "  ", "must say who"),
        ],
    )
    def test_a_reversal_must_say_why_and_for_whom(
        self, client, uow_factory, field, blank, refusal
    ) -> None:
        open_world(uow_factory)
        target = _transfer(uow_factory)
        reversal_id = f"{uuid4()}:reverse"

        response = _reverse(client, target.operation_id, operation_id=reversal_id, **{field: blank})

        assert response.status_code == 422
        assert refusal in response.json()["detail"]
        assert _balance(client, ALICE) == 875  # nothing moved
        # ... and nothing was recorded: the id is still free to post with.
        assert _reverse(client, target.operation_id, operation_id=reversal_id).json()["result"] == "POSTED"

    @pytest.mark.parametrize(
        "body",
        [
            {"reason": "why", "requested_by": "who"},  # no operation id
            {"operation_id": "t:reverse", "requested_by": "who"},  # no reason
            {"operation_id": "t:reverse", "reason": "why"},  # no requester
            {"operation_id": "bad id!", "reason": "why", "requested_by": "who"},
            {"operation_id": "t:reverse", "reason": "x" * 501, "requested_by": "who"},
            {"operation_id": "t:reverse", "reason": "why", "requested_by": "w" * 129},
        ],
    )
    def test_a_request_that_is_not_well_formed_is_422(self, client, uow_factory, body) -> None:
        open_world(uow_factory)
        target = _transfer(uow_factory)

        response = client.post(f"{OPERATIONS}/{target.operation_id}/reverse", json=body, headers=AUTH)

        assert response.status_code == 422
        assert _balance(client, ALICE) == 875

    def test_an_operation_id_that_cannot_be_one_is_422(self, client, uow_factory) -> None:
        open_world(uow_factory)

        response = client.post(
            f"{OPERATIONS}/bad%20id/reverse",
            json={"operation_id": "transfer-42:reverse", **JUSTIFICATION},
            headers=AUTH,
        )

        assert response.status_code == 422
        assert "invalid operation id" in response.json()["detail"]


class TestTheDocumentedContract:
    def test_the_api_document_describes_the_reversal(self, client) -> None:
        document = client.get("/openapi.json").json()

        operation = document["paths"][f"{OPERATIONS}/{{operation_id}}/reverse"]["post"]
        assert operation["tags"] == ["operations"]
        body = document["components"]["schemas"]["OperationReverseRequest"]["properties"]
        assert set(body) == {"operation_id", "reason", "requested_by"}
        # The id's shape is the domain's own rule, documented once for every endpoint.
        assert body["operation_id"]["pattern"] == OPERATION_ID_PATTERN
        reservation = document["components"]["schemas"]["ReservationCreateRequest"]["properties"]
        assert reservation["operation_id"]["pattern"] == OPERATION_ID_PATTERN
