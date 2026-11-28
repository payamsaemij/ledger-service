"""The operations API, correcting a posted entry: reversing and adjusting it.

Every test goes through the real application (routers, the service-token
check, the use cases, the real unit of work on the scratch database). Alice
starts with 1,000 and every other account at zero; the entry the tests
correct is Alice paying Bob 100 and a fee of 25, posted the way a service
posts its transfers.

A posted entry is never edited or deleted. A correction is a NEW entry that
names the one it corrects and says why it was made and who asked for it.
"""

from uuid import UUID, uuid4

import pytest

from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.domain.ledger import Direction
from app.domain.ledger.value_objects.operation_id import OPERATION_ID_PATTERN
from tests.support.api import ACCOUNTS, AUTH, OPERATIONS, TRANSFER
from tests.support.ledger import ALICE, BOB, CASH, FEE, line
from tests.support.world import open_world

JUSTIFICATION = {"reason": "sent twice", "requested_by": "transfer-service"}
VERDICTS = {"POSTED", "DUPLICATE", "INSUFFICIENT_FUNDS", "ACCOUNT_INELIGIBLE"}


def _post(uow_factory, lines):
    """A plain journal entry, for what the tests arrange around the entry they correct."""
    return PostJournalHandler(uow_factory()).handle(PostJournalCommand(f"{uuid4()}:post", lines))


def _transfer(client) -> str:
    """The entry every test corrects — Alice pays Bob 100 and a fee of 25 — by operation id."""
    response = client.post(OPERATIONS, json=TRANSFER, headers=AUTH)
    assert response.json()["result"] == "POSTED", response.text
    return TRANSFER["operation_id"]


def _post_transfer(client, operation_id: str) -> str:
    """The same transfer posted once more, under another operation id."""
    response = client.post(OPERATIONS, json={**TRANSFER, "operation_id": operation_id}, headers=AUTH)
    assert response.json()["result"] == "POSTED", response.text
    return operation_id


def _entry_of(client, operation_id: str) -> UUID:
    """The entry posted under ``operation_id``, read back the way a caller would."""
    response = client.get(f"{OPERATIONS}/{operation_id}", headers=AUTH)
    assert response.json()["result"] == "DUPLICATE", response.text
    return UUID(response.json()["journal_entry_id"])


def _reverse(client, target: str, headers=AUTH, **overrides):
    body = {"operation_id": f"{uuid4()}:reverse", **JUSTIFICATION, **overrides}
    return client.post(f"{OPERATIONS}/{target}/reverse", json=body, headers=headers)


def _leg(account, direction: str, amount: int) -> dict:
    return {"account_reference": str(account), "direction": direction, "amount": amount}


#: The fee of the transfer given back to Alice, out of the fee income it went to.
FEE_RETURNED = [_leg(ALICE, "CREDIT", 25), _leg(FEE, "DEBIT", 25)]

WAIVED = {"reason": "the fee was waived", "requested_by": "back-office"}


def _adjust(client, target: str, lines=None, headers=AUTH, **overrides):
    body = {
        "operation_id": f"{uuid4()}:adjust",
        **WAIVED,
        "lines": FEE_RETURNED if lines is None else lines,
        **overrides,
    }
    return client.post(f"{OPERATIONS}/{target}/adjust", json=body, headers=headers)


def _balance(client, account=ALICE) -> int:
    return client.get(f"{ACCOUNTS}/{account}/balance", headers=AUTH).json()["balance"]


def _correction_row(uow_factory, entry_id) -> tuple:
    """What one stored entry says about the entry it corrects, and why it exists."""
    with uow_factory() as uow:
        entry = uow.journal.get(entry_id)
        uow.rollback()
    assert entry is not None
    return (
        entry.reverses_entry_id,
        entry.adjusts_entry_id,
        entry.reason,
        entry.requested_by,
    )


class TestAuthentication:
    @pytest.mark.parametrize("correct", [_reverse, _adjust], ids=["a reversal", "an adjustment"])
    def test_a_correction_refuses_a_call_without_the_token(self, client, uow_factory, correct) -> None:
        open_world(uow_factory)
        target = _transfer(client)

        response = correct(client, target, headers={})

        assert response.status_code == 401
        assert response.json() == {"detail": "invalid or missing service token"}
        assert _balance(client) == 875  # nothing happened


class TestReversingAPosting:
    def test_a_reversal_is_200_posted_and_puts_every_account_back(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(client)
        assert (_balance(client, ALICE), _balance(client, BOB), _balance(client, FEE)) == (875, 100, 25)

        response = _reverse(client, target, operation_id="transfer-42:reverse")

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
        target = _transfer(client)
        posted = _entry_of(client, target)
        response = _reverse(client, target, operation_id="transfer-42:reverse")

        reversal_id = UUID(response.json()["journal_entry_id"])

        assert _correction_row(uow_factory, reversal_id) == (
            posted,
            None,
            "sent twice",
            "transfer-service",
        )
        assert _correction_row(uow_factory, posted) == (None, None, None, None)  # untouched

    def test_the_statement_shows_the_reversal_against_the_entry_it_undoes(
        self, client, uow_factory
    ) -> None:
        open_world(uow_factory)
        target = _transfer(client)
        posted = _entry_of(client, target)
        _reverse(client, target)

        statement = client.get(f"{ACCOUNTS}/{ALICE}/statement", headers=AUTH).json()

        newest, undone = statement["lines"][0], statement["lines"][1]
        assert newest["reverses_entry_id"] == str(posted)
        assert (newest["direction"], newest["amount"]) == ("CREDIT", 125)
        assert (undone["reverses_entry_id"], undone["direction"], undone["amount"]) == (None, "DEBIT", 125)
        assert (statement["opening_balance"], statement["closing_balance"]) == (0, 1_000)

    def test_a_retried_reversal_is_200_duplicate_and_moves_nothing_again(
        self, client, uow_factory
    ) -> None:
        open_world(uow_factory)
        target = _transfer(client)
        first = _reverse(client, target, operation_id="transfer-42:reverse").json()

        second = _reverse(
            client, target, operation_id="transfer-42:reverse", reason="typed again"
        )

        assert second.status_code == 200
        body = second.json()
        assert (body["result"], body["replayed"]) == ("DUPLICATE", True)
        assert body["journal_entry_id"] == first["journal_entry_id"]
        assert _balance(client, ALICE) == 1_000


class TestAdjustingAPosting:
    def test_an_adjustment_is_200_posted_and_moves_exactly_its_lines(self, client, uow_factory) -> None:
        """The fee of a transfer is given back: that leg is corrected, the rest stands."""
        open_world(uow_factory)
        target = _transfer(client)
        posted = _entry_of(client, target)

        response = _adjust(client, target, operation_id="transfer-42:adjust")

        assert response.status_code == 200
        body = response.json()
        assert body == {
            "operation_id": "transfer-42:adjust",
            "result": "POSTED",
            "journal_entry_id": body["journal_entry_id"],
            "detail": None,
            "replayed": False,
        }
        assert (_balance(client, ALICE), _balance(client, BOB), _balance(client, FEE)) == (900, 100, 0)
        assert _correction_row(uow_factory, UUID(body["journal_entry_id"])) == (
            None,
            posted,
            "the fee was waived",
            "back-office",
        )
        assert _correction_row(uow_factory, posted) == (None, None, None, None)  # untouched

    def test_an_adjustment_can_complete_an_entry_that_was_posted_short(self, client, uow_factory) -> None:
        """Bob was meant to receive 200: the missing 100 follow on the same accounts."""
        open_world(uow_factory)
        target = _transfer(client)  # Bob received 100
        lines = [_leg(ALICE, "DEBIT", 100), _leg(BOB, "CREDIT", 100)]

        response = _adjust(client, target, lines)

        assert response.json()["result"] == "POSTED"
        assert (_balance(client, ALICE), _balance(client, BOB), _balance(client, FEE)) == (775, 200, 25)

    def test_an_entry_is_adjusted_more_than_once(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(client)

        first = _adjust(client, target).json()
        second = _adjust(client, target, [_leg(ALICE, "DEBIT", 100), _leg(BOB, "CREDIT", 100)]).json()

        assert (first["result"], second["result"]) == ("POSTED", "POSTED")
        assert first["journal_entry_id"] != second["journal_entry_id"]
        assert (_balance(client, ALICE), _balance(client, BOB)) == (800, 200)  # 1,000 + 25 − 125 − 100

    def test_a_retried_adjustment_is_200_duplicate_and_moves_nothing_again(
        self, client, uow_factory
    ) -> None:
        open_world(uow_factory)
        target = _transfer(client)
        first = _adjust(client, target, operation_id="transfer-42:adjust").json()

        second = _adjust(client, target, operation_id="transfer-42:adjust", reason="typed again")

        assert second.status_code == 200
        body = second.json()
        assert (body["result"], body["replayed"]) == ("DUPLICATE", True)
        assert body["journal_entry_id"] == first["journal_entry_id"]
        assert _balance(client, ALICE) == 900

    def test_the_statement_shows_the_adjustment_as_the_next_entry(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(client)
        adjustment = _adjust(client, target, operation_id="transfer-42:adjust").json()

        statement = client.get(f"{ACCOUNTS}/{ALICE}/statement", headers=AUTH).json()

        newest = statement["lines"][0]
        assert newest["entry_id"] == adjustment["journal_entry_id"]
        assert (newest["operation_id"], newest["direction"], newest["amount"]) == (
            "transfer-42:adjust",
            "CREDIT",
            25,
        )
        assert (statement["opening_balance"], statement["closing_balance"]) == (0, 900)

    def test_money_that_is_not_there_cannot_be_adjusted(self, client, uow_factory) -> None:
        """The fee income holds exactly the fee, and the bank passed it on."""
        open_world(uow_factory)
        target = _transfer(client)
        _post(uow_factory, (line(FEE, Direction.DEBIT, 25), line(BOB, Direction.CREDIT, 25)))

        response = _adjust(client, target, operation_id="transfer-42:adjust")

        assert response.status_code == 200
        body = response.json()
        assert (body["result"], body["journal_entry_id"], body["replayed"]) == (
            "INSUFFICIENT_FUNDS",
            None,
            False,
        )
        assert body["detail"]
        assert (_balance(client, ALICE), _balance(client, FEE)) == (875, 0)  # nothing moved

        # The fee comes back to the fee income: still adjustable, under a NEW operation id.
        _post(uow_factory, (line(BOB, Direction.DEBIT, 25), line(FEE, Direction.CREDIT, 25)))
        retried = _adjust(client, target, operation_id="transfer-42:adjust-2")

        assert retried.json()["result"] == "POSTED"
        assert (_balance(client, ALICE), _balance(client, FEE)) == (900, 0)


class TestWhatNoCorrectionMayDo:
    @pytest.mark.parametrize("correct", [_reverse, _adjust], ids=["a reversal", "an adjustment"])
    def test_nothing_posted_under_the_operation_is_404(self, client, uow_factory, correct) -> None:
        open_world(uow_factory)

        response = correct(client, "nope:1")

        assert response.status_code == 404
        assert response.json()["detail"] == "operation 'nope:1' is unknown: nothing was posted under it"

    @pytest.mark.parametrize("correct", [_reverse, _adjust], ids=["a reversal", "an adjustment"])
    def test_an_operation_that_was_refused_has_nothing_to_correct(
        self, client, uow_factory, correct
    ) -> None:
        open_world(uow_factory)
        refused = client.post(
            OPERATIONS,
            json={**TRANSFER, "operation_id": "transfer-43:execute", "amount": 10_000},
            headers=AUTH,
        )
        assert refused.json()["result"] == "INSUFFICIENT_FUNDS"

        response = correct(client, "transfer-43:execute")

        assert response.status_code == 404
        assert response.json()["detail"] == (
            "operation 'transfer-43:execute' was refused (INSUFFICIENT_FUNDS);"
            " nothing was posted under it"
        )

    def test_an_entry_is_corrected_only_while_it_is_not_reversed(self, client, uow_factory) -> None:
        """``409`` is this API's word for "already done", and only for that."""
        open_world(uow_factory)
        target = _transfer(client)
        reversal = _reverse(client, target, operation_id="transfer-42:reverse").json()

        response = _adjust(client, target)

        assert response.status_code == 409
        detail = response.json()["detail"]
        assert "is already reversed" in detail
        assert "'transfer-42:reverse'" in detail and reversal["journal_entry_id"] in detail
        assert _balance(client, ALICE) == 1_000

    def test_a_reversal_cannot_be_reversed(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(client)
        _reverse(client, target, operation_id="transfer-42:reverse")

        response = _reverse(client, "transfer-42:reverse")

        assert response.status_code == 422
        assert "is itself a reversal" in response.json()["detail"]

    def test_a_reversal_cannot_be_adjusted(self, client, uow_factory) -> None:
        """It undoes an entry already: what is wrong with it is corrected by posting the entry again."""
        open_world(uow_factory)
        target = _transfer(client)
        _reverse(client, target, operation_id="transfer-42:reverse")

        response = _adjust(client, "transfer-42:reverse")

        assert response.status_code == 422
        assert "is a reversal; it cannot be adjusted" in response.json()["detail"]

    def test_an_adjusted_entry_is_not_reversed_until_its_adjustments_are(
        self, client, uow_factory
    ) -> None:
        open_world(uow_factory)
        target = _transfer(client)
        _adjust(client, target)
        assert _balance(client, ALICE) == 900

        response = _reverse(client, target)

        assert response.status_code == 422
        assert "reverse them first" in response.json()["detail"]
        assert _balance(client, ALICE) == 900  # nothing moved

    def test_the_same_operation_id_for_another_reversal_is_422_never_409(
        self, client, uow_factory
    ) -> None:
        """The callers of this API read every 409 as "already done". A reused
        operation id is not that: it must not look like a duplicate."""
        open_world(uow_factory)
        first = _transfer(client)
        second = _post_transfer(client, "transfer-43:execute")
        _reverse(client, first, operation_id="transfer-42:reverse")

        response = _reverse(client, second, operation_id="transfer-42:reverse")

        assert response.status_code == 422
        assert "different request" in response.json()["detail"]
        assert (_balance(client, ALICE), _balance(client, BOB)) == (875, 100)  # the second stands

    def test_an_operation_id_belongs_to_one_request_whatever_the_endpoint(
        self, client, uow_factory
    ) -> None:
        """An id a reversal used is not an adjustment's to reuse, nor the other way round."""
        open_world(uow_factory)
        _transfer(client)
        second = _post_transfer(client, "transfer-43:execute")

        reversal = _reverse(client, TRANSFER["operation_id"], operation_id="transfer-99:correction")
        adjusted = _adjust(client, second, operation_id="transfer-99:correction")
        reversed_after_adjusting = _reverse(client, second, operation_id="transfer-98:correction")
        adjusted_after_reversing = _adjust(client, second, operation_id="transfer-98:correction")

        assert (reversal.json()["result"], reversed_after_adjusting.json()["result"]) == (
            "POSTED",
            "POSTED",
        )
        for response in (adjusted, adjusted_after_reversing):
            assert response.status_code == 422
            assert "different request" in response.json()["detail"]
        # Both transfers are undone; neither id did a second thing.
        assert (_balance(client, ALICE), _balance(client, BOB), _balance(client, FEE)) == (1_000, 0, 0)

    @pytest.mark.parametrize("correct", [_reverse, _adjust], ids=["a reversal", "an adjustment"])
    @pytest.mark.parametrize(
        ("field", "blank", "refusal"),
        [
            ("reason", "   ", "must say why"),
            ("requested_by", "  ", "must say who"),
        ],
    )
    def test_a_correction_must_say_why_and_for_whom(
        self, client, uow_factory, correct, field, blank, refusal
    ) -> None:
        open_world(uow_factory)
        target = _transfer(client)
        correction_id = f"{uuid4()}:correction"

        response = correct(client, target, operation_id=correction_id, **{field: blank})

        assert response.status_code == 422
        assert refusal in response.json()["detail"]
        assert _balance(client, ALICE) == 875  # nothing moved
        # ... and nothing was recorded: the id is still free to correct with.
        assert correct(client, target, operation_id=correction_id).json()["result"] == "POSTED"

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
    def test_a_reversal_that_is_not_well_formed_is_422(self, client, uow_factory, body) -> None:
        open_world(uow_factory)
        target = _transfer(client)

        response = client.post(f"{OPERATIONS}/{target}/reverse", json=body, headers=AUTH)

        assert response.status_code == 422
        assert _balance(client, ALICE) == 875

    @pytest.mark.parametrize(
        "body",
        [
            {"reason": "why", "requested_by": "who", "lines": FEE_RETURNED},  # no operation id
            {"operation_id": "t:adjust", "requested_by": "who", "lines": FEE_RETURNED},  # no reason
            {"operation_id": "t:adjust", "reason": "why", "lines": FEE_RETURNED},  # no requester
            {"operation_id": "bad id!", "reason": "why", "requested_by": "who", "lines": FEE_RETURNED},
            {"operation_id": "t:adjust", "reason": "x" * 501, "requested_by": "who", "lines": FEE_RETURNED},
            {"operation_id": "t:adjust", "reason": "why", "requested_by": "w" * 129, "lines": FEE_RETURNED},
            {"operation_id": "t:adjust", "reason": "why", "requested_by": "who"},  # no lines
            {"operation_id": "t:adjust", "reason": "why", "requested_by": "who", "lines": []},
            {"operation_id": "t:adjust", "reason": "why", "requested_by": "who", "lines": FEE_RETURNED[:1]},
            {
                "operation_id": "t:adjust",
                "reason": "why",
                "requested_by": "who",
                "lines": [_leg("not a reference!", "DEBIT", 25), _leg(ALICE, "CREDIT", 25)],
            },
            {
                "operation_id": "t:adjust",
                "reason": "why",
                "requested_by": "who",
                "lines": [_leg(FEE, "DEBIT", 0), _leg(ALICE, "CREDIT", 25)],
            },
        ],
    )
    def test_an_adjustment_that_is_not_well_formed_is_422(self, client, uow_factory, body) -> None:
        open_world(uow_factory)
        target = _transfer(client)

        response = client.post(f"{OPERATIONS}/{target}/adjust", json=body, headers=AUTH)

        assert response.status_code == 422
        assert _balance(client, ALICE) == 875

    @pytest.mark.parametrize("correction", ["reverse", "adjust"])
    def test_an_operation_id_that_cannot_be_one_is_422(self, client, uow_factory, correction) -> None:
        open_world(uow_factory)
        body = {
            "operation_id": "transfer-42:correction",
            **JUSTIFICATION,
            "lines": FEE_RETURNED,
        }

        response = client.post(f"{OPERATIONS}/bad%20id/{correction}", json=body, headers=AUTH)

        assert response.status_code == 422
        assert "invalid operation id" in response.json()["detail"]


class TestWhatAnAdjustmentMayNotDo:
    def test_it_cannot_reach_an_account_of_another_entry(self, client, uow_factory) -> None:
        """Money to an account the entry never touched is a new posting, not a correction."""
        open_world(uow_factory)
        target = _transfer(client)

        response = _adjust(client, target, [_leg(BOB, "DEBIT", 25), _leg(CASH, "CREDIT", 25)])

        assert response.status_code == 422
        assert "CASH are not among them" in response.json()["detail"]  # and only CASH is named
        assert (_balance(client, ALICE), _balance(client, BOB)) == (875, 100)  # nothing moved

    def test_it_must_balance_like_any_entry(self, client, uow_factory) -> None:
        open_world(uow_factory)
        target = _transfer(client)
        correction_id = "transfer-42:adjust"

        response = _adjust(
            client, target, [_leg(ALICE, "CREDIT", 25), _leg(FEE, "DEBIT", 20)], operation_id=correction_id
        )

        assert response.status_code == 422
        assert "unbalanced" in response.json()["detail"]
        assert _balance(client, ALICE) == 875  # nothing moved
        # ... and nothing was recorded: the id is still free to correct with.
        assert _adjust(client, target, operation_id=correction_id).json()["result"] == "POSTED"

    def test_the_same_operation_id_for_another_adjustment_is_422_never_409(
        self, client, uow_factory
    ) -> None:
        open_world(uow_factory)
        target = _transfer(client)
        _adjust(client, target, operation_id="transfer-42:adjust")
        assert _balance(client, ALICE) == 900

        response = _adjust(
            client,
            target,
            [_leg(ALICE, "DEBIT", 50), _leg(BOB, "CREDIT", 50)],
            operation_id="transfer-42:adjust",
        )

        assert response.status_code == 422
        assert "different request" in response.json()["detail"]
        assert _balance(client, ALICE) == 900  # the fee returned stands, the other request never happened


class TestTheDocumentedContract:
    def test_the_api_document_describes_the_corrections(self, client) -> None:
        document = client.get("/openapi.json").json()
        schemas = document["components"]["schemas"]

        for correction in ("reverse", "adjust"):
            operation = document["paths"][f"{OPERATIONS}/{{operation_id}}/{correction}"]["post"]
            assert operation["tags"] == ["operations"]
        reversal = schemas["OperationReverseRequest"]["properties"]
        assert set(reversal) == {"operation_id", "reason", "requested_by"}
        adjustment = schemas["OperationAdjustRequest"]["properties"]
        assert set(adjustment) == {"operation_id", "reason", "requested_by", "lines"}
        # The id's shape is the domain's own rule, documented once for every endpoint.
        assert reversal["operation_id"]["pattern"] == OPERATION_ID_PATTERN
        assert adjustment["operation_id"]["pattern"] == OPERATION_ID_PATTERN
        reservation = schemas["ReservationCreateRequest"]["properties"]
        assert reservation["operation_id"]["pattern"] == OPERATION_ID_PATTERN
