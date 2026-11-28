"""The operations API: posting the bank's operations, and asking what became of one.

Every test goes through the real application (routers, the service-token
check, the use cases, the real unit of work on the scratch database). The
ledger's own accounts are there because the service opens them when it
starts (nothing in a request opens them); Alice starts with 1,000 and Bob
with nothing.

Two rules run through these tests. Every outcome the ledger DECIDED is a
``200`` with a verdict in the body — posted, already recorded, or refused
and why — so a caller never parses a message or a status code to learn what
happened to its money. And every outcome is final for the operation id it
was recorded under: a request sent again is answered, never posted twice.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.domain.ledger import LedgerAccountStatus, PostingKind
from app.domain.ledger.value_objects.operation_id import OPERATION_ID_PATTERN
from tests.support.api import ACCOUNTS, AUTH, OPERATIONS, RESERVATIONS, TRANSFER
from tests.support.database import count
from tests.support.ledger import ALICE, BOB, CASH, FEE, INTEREST, LOANS, RAIL, status_changed
from tests.support.world import open_world

OPERATION = TRANSFER["operation_id"]
#: A well-formed number of an account this ledger does not hold.
UNOPENED = "903019700101123459"
EXTERNAL_TRANSFER = {
    "operation_id": "transfer-43:execute",
    "type": "EXTERNAL_TRANSFER",
    "source_account_reference": str(ALICE),
    "amount": 500,
    "fee": 25,
}
DISBURSEMENT = {
    "operation_id": "loan-7:disburse",
    "type": "LOAN_DISBURSEMENT",
    "account_reference": str(BOB),
    "amount": 5_000,
}
REPAYMENT = {
    "operation_id": "loan-7:repayment-1",
    "type": "LOAN_REPAYMENT",
    "account_reference": str(BOB),
    "amount": 1_100,
    "interest": 100,
}
REQUESTS = {
    "TransferRequest": ("TRANSFER", TRANSFER),
    "ExternalTransferRequest": ("EXTERNAL_TRANSFER", EXTERNAL_TRANSFER),
    "LoanDisbursementRequest": ("LOAN_DISBURSEMENT", DISBURSEMENT),
    "LoanRepaymentRequest": ("LOAN_REPAYMENT", REPAYMENT),
}

#: The six accounts an operation can move, in a fixed order: Alice, Bob, the
#: settlements in transit, the loans, the fee income, the interest income.
BOOKED = (ALICE, BOB, RAIL, LOANS, FEE, INTEREST)
UNTOUCHED = (1_000, 0, 0, 0, 0, 0)
TRANSFERRED = (875, 100, 0, 0, 25, 0)


def _send(client, request: dict, headers=AUTH):
    return client.post(OPERATIONS, json=request, headers=headers)


def _post(client, **changes):
    """The transfer request, with ``changes`` over its own fields."""
    return _send(client, {**TRANSFER, **changes})


def _posted(client, request=None, **changes) -> dict:
    """The answer to posting ``request``, which must say ``POSTED``."""
    response = _send(client, {**(TRANSFER if request is None else request), **changes})
    assert response.status_code == 200 and response.json()["result"] == "POSTED", response.text
    return response.json()


def _status(client, operation_id: str):
    return client.get(f"{OPERATIONS}/{operation_id}", headers=AUTH)


def _balance(client, account=ALICE) -> int:
    return client.get(f"{ACCOUNTS}/{account}/balance", headers=AUTH).json()["balance"]


def _books(client) -> tuple[int, ...]:
    """What the six accounts hold, in the order of ``BOOKED``."""
    return tuple(_balance(client, account) for account in BOOKED)


def _entry(uow_factory, entry_id: UUID):
    with uow_factory() as uow:
        entry = uow.journal.get(entry_id)
        uow.rollback()
    assert entry is not None
    return entry


def _reported(uow_factory, status: LedgerAccountStatus, account=ALICE) -> None:
    """Account Service has reported that ``account`` is now ``status``."""
    with uow_factory() as uow:
        current = uow.accounts.get_locked({account})[account]
        uow.accounts.save(status_changed(current, status))
        uow.commit()


class TestAuthentication:
    @pytest.mark.parametrize("headers", [{}, {"X-Service-Token": "not-the-token"}], ids=["no token", "a wrong token"])
    @pytest.mark.parametrize(
        "call",
        [
            lambda c, headers: c.post(OPERATIONS, json=TRANSFER, headers=headers),
            lambda c, headers: c.get(f"{OPERATIONS}/{OPERATION}", headers=headers),
        ],
        ids=["posting an operation", "asking for an operation"],
    )
    def test_every_endpoint_refuses_a_call_it_cannot_trust(self, client, uow_factory, call, headers) -> None:
        open_world(uow_factory)

        response = call(client, headers)

        assert response.status_code == 401
        assert response.json() == {"detail": "invalid or missing service token"}
        assert _books(client) == UNTOUCHED


class TestPostingATransfer:
    def test_a_transfer_is_200_posted_and_answers_with_its_verdict(self, client, uow_factory) -> None:
        open_world(uow_factory)

        response = _post(client)

        assert response.status_code == 200
        body = response.json()
        assert body == {
            "operation_id": OPERATION,
            "result": "POSTED",
            "journal_entry_id": body["journal_entry_id"],
            "detail": None,
            "replayed": False,
        }
        assert _books(client) == TRANSFERRED
        # Which operation an entry books is kept with the entry.
        assert _entry(uow_factory, UUID(body["journal_entry_id"])).kind is PostingKind.TRANSFER

    def test_the_entry_it_answers_with_is_the_one_on_the_statement(self, client, uow_factory) -> None:
        open_world(uow_factory)
        posted = _posted(client)

        statement = client.get(f"{ACCOUNTS}/{ALICE}/statement", headers=AUTH).json()

        newest = statement["lines"][0]
        assert newest["entry_id"] == posted["journal_entry_id"]
        assert (newest["operation_id"], newest["direction"], newest["amount"]) == (OPERATION, "DEBIT", 125)
        assert newest["balance_after"] == 875

    @pytest.mark.parametrize("send_the_fee", [True, False], ids=["a fee of zero", "no fee sent at all"])
    def test_without_a_fee_the_source_pays_the_amount_and_nothing_else(
        self, client, uow_factory, send_the_fee
    ) -> None:
        open_world(uow_factory)
        without_a_fee = {field: value for field, value in TRANSFER.items() if field != "fee"}
        posted = _posted(client, fee=0) if send_the_fee else _posted(client, without_a_fee)

        assert _books(client) == (900, 100, 0, 0, 0, 0)
        lines = _entry(uow_factory, UUID(posted["journal_entry_id"])).lines
        assert [(line.account, line.direction.value, line.amount.amount) for line in lines] == [
            (ALICE, "DEBIT", 100),
            (BOB, "CREDIT", 100),
        ]

    def test_held_money_is_not_a_transfers_to_take(self, client, uow_factory) -> None:
        """Alice holds 1,000, but a hold keeps 900 of it out of reach."""
        open_world(uow_factory)
        in_an_hour = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        placed = client.post(
            RESERVATIONS,
            json={
                "operation_id": "hold-1:place",
                "account_reference": str(ALICE),
                "amount": 900,
                "expires_at": in_an_hour,
            },
            headers=AUTH,
        )
        assert placed.status_code == 201

        response = _post(client)

        assert response.json()["result"] == "INSUFFICIENT_FUNDS"
        assert _books(client) == UNTOUCHED


class TestPostingAnExternalTransfer:
    def test_the_amount_waits_in_transit_and_the_bank_keeps_the_fee(self, client, uow_factory) -> None:
        open_world(uow_factory)

        posted = _posted(client, EXTERNAL_TRANSFER)

        assert _books(client) == (475, 0, 500, 0, 25, 0)
        assert _entry(uow_factory, UUID(posted["journal_entry_id"])).kind is PostingKind.EXTERNAL_TRANSFER


class TestPostingALoan:
    def test_a_disbursement_creates_the_borrower_balance_out_of_a_loan(self, client, uow_factory) -> None:
        """Nothing leaves the bank's cash: a loan asset and the borrower's deposit appear together."""
        open_world(uow_factory)

        posted = _posted(client, DISBURSEMENT)

        assert _books(client) == (1_000, 5_000, 0, 5_000, 0, 0)
        assert _balance(client, CASH) == 1_000
        assert _entry(uow_factory, UUID(posted["journal_entry_id"])).kind is PostingKind.LOAN_DISBURSEMENT

    def test_a_repayment_pays_the_loan_down_and_books_the_interest(self, client, uow_factory) -> None:
        open_world(uow_factory)
        _posted(client, DISBURSEMENT)

        posted = _posted(client, REPAYMENT)

        assert _books(client) == (1_000, 3_900, 0, 4_000, 0, 100)
        assert _entry(uow_factory, UUID(posted["journal_entry_id"])).kind is PostingKind.LOAN_REPAYMENT

    def test_a_repayment_without_interest_pays_the_loan_down_in_full(self, client, uow_factory) -> None:
        open_world(uow_factory)
        _posted(client, DISBURSEMENT)

        _posted(client, REPAYMENT, interest=0)

        assert _books(client) == (1_000, 3_900, 0, 3_900, 0, 0)

    def test_a_repayment_cannot_pay_down_more_than_the_bank_is_owed(self, client, uow_factory) -> None:
        """The loans account never goes below zero, whoever can afford the payment."""
        open_world(uow_factory)
        _posted(client, {**DISBURSEMENT, "amount": 500})  # all the bank is owed

        response = _send(
            client, {**REPAYMENT, "account_reference": str(ALICE), "amount": 600, "interest": 0}
        )

        assert response.status_code == 200
        assert response.json()["result"] == "INSUFFICIENT_FUNDS"
        assert "'LOANS'" in response.json()["detail"]  # the loan account is what is short, not Alice
        assert (_balance(client, ALICE), _balance(client, LOANS)) == (1_000, 500)  # nothing moved

    def test_a_borrower_who_cannot_pay_is_refused(self, client, uow_factory) -> None:
        """Bob owes 5,000 and holds nothing: not one Rial of the loan is paid down."""
        open_world(uow_factory)
        _posted(client, DISBURSEMENT)
        _posted(
            client,
            {
                **EXTERNAL_TRANSFER,
                "operation_id": "transfer-44:execute",
                "source_account_reference": str(BOB),
                "amount": 4_975,
            },
        )
        assert _balance(client, BOB) == 0

        response = _send(client, REPAYMENT)

        assert response.status_code == 200
        assert response.json()["result"] == "INSUFFICIENT_FUNDS"
        assert (_balance(client, BOB), _balance(client, LOANS)) == (0, 5_000)


class TestWhatTheLedgerDecides:
    """A valid request the ledger cannot post is answered, never failed: ``200``, a verdict, and why."""

    def test_a_transfer_the_source_cannot_afford_is_200_insufficient_funds(self, client, uow_factory) -> None:
        open_world(uow_factory)

        response = _post(client, amount=5_000)

        assert response.status_code == 200
        body = response.json()
        assert body == {
            "operation_id": OPERATION,
            "result": "INSUFFICIENT_FUNDS",
            "journal_entry_id": None,
            "detail": body["detail"],
            "replayed": False,
        }
        assert "below its floor" in body["detail"]
        assert _books(client) == UNTOUCHED

    def test_the_fee_is_part_of_what_the_source_must_have(self, client, uow_factory) -> None:
        open_world(uow_factory)

        exact = _posted(client, operation_id="transfer-44:execute", amount=1_000, fee=0)
        over = _post(client, operation_id="transfer-45:execute", amount=1_000, fee=25)

        assert exact["result"] == "POSTED"  # Alice held exactly 1,000
        assert over.json()["result"] == "INSUFFICIENT_FUNDS"
        assert _balance(client, ALICE) == 0

    def test_an_operation_on_an_account_the_ledger_does_not_hold_is_200_account_ineligible(
        self, client, uow_factory
    ) -> None:
        open_world(uow_factory)

        response = _post(client, destination_account_reference=UNOPENED)

        assert response.status_code == 200
        body = response.json()
        assert body["result"] == "ACCOUNT_INELIGIBLE"
        assert body["journal_entry_id"] is None
        assert "is not provisioned in the ledger" in body["detail"]
        assert _books(client) == UNTOUCHED

    def test_money_never_leaves_a_frozen_account(self, client, uow_factory) -> None:
        open_world(uow_factory)
        _reported(uow_factory, LedgerAccountStatus.FROZEN)

        response = _post(client)

        assert response.json()["result"] == "ACCOUNT_INELIGIBLE"
        assert "FROZEN" in response.json()["detail"]
        assert _books(client) == UNTOUCHED

    def test_money_still_arrives_in_a_frozen_account(self, client, uow_factory) -> None:
        """A refund may reach a frozen account; nothing leaves it."""
        open_world(uow_factory)
        _reported(uow_factory, LedgerAccountStatus.FROZEN, BOB)

        assert _posted(client)["result"] == "POSTED"
        assert _books(client) == TRANSFERRED

    def test_a_blocked_account_takes_nothing(self, client, uow_factory) -> None:
        open_world(uow_factory)
        _reported(uow_factory, LedgerAccountStatus.BLOCKED, BOB)

        response = _post(client)

        assert response.json()["result"] == "ACCOUNT_INELIGIBLE"
        assert "BLOCKED" in response.json()["detail"]
        assert _books(client) == UNTOUCHED


class TestSendingTheSameRequestAgain:
    def test_the_same_request_again_is_200_duplicate_and_moves_nothing_again(
        self, client, uow_factory, maintenance_engine
    ) -> None:
        open_world(uow_factory)
        first = _posted(client)

        second = _post(client)

        assert second.status_code == 200
        assert second.json() == {**first, "result": "DUPLICATE", "replayed": True}
        assert _books(client) == TRANSFERRED
        assert count(maintenance_engine, "journal_entries") == 2  # the deposit and the transfer, once

    def test_the_same_operation_id_for_another_request_is_422_never_409(self, client, uow_factory) -> None:
        """The callers of this API read every 409 as "already done". A reused
        operation id is not that: it must not look like a duplicate."""
        open_world(uow_factory)
        _posted(client)

        response = _post(client, amount=200)

        assert response.status_code == 422
        assert "different request" in response.json()["detail"]
        assert _books(client) == TRANSFERRED  # the other request never happened

    def test_an_operation_id_belongs_to_one_operation_whatever_its_type(self, client, uow_factory) -> None:
        open_world(uow_factory)
        _posted(client)

        response = _send(client, {**DISBURSEMENT, "operation_id": OPERATION})

        assert response.status_code == 422
        assert "different request" in response.json()["detail"]
        assert _books(client) == TRANSFERRED  # no loan was made

    def test_a_refused_operation_stays_refused_under_its_id(self, client, uow_factory) -> None:
        """The id answered "refused" once and will answer it forever, whatever changes."""
        open_world(uow_factory)
        refused = _post(client, amount=5_000).json()
        assert refused["result"] == "INSUFFICIENT_FUNDS"
        _posted(client, {**DISBURSEMENT, "account_reference": str(ALICE)})  # she can afford it now

        again = _post(client, amount=5_000)
        under_a_new_id = _post(client, amount=5_000, operation_id="transfer-43:execute")

        assert again.json() == {**refused, "replayed": True}
        assert under_a_new_id.json()["result"] == "POSTED"
        assert _books(client) == (975, 5_000, 0, 5_000, 25, 0)  # 1,000 + 5,000 − 5,025

    def test_a_reversed_operation_is_not_posted_again_by_a_retry(self, client, uow_factory) -> None:
        """The transfer was undone after it posted; a request repeated from before
        then answers "already recorded" — it does not post it a second time."""
        open_world(uow_factory)
        posted = _posted(client)
        reversal = client.post(
            f"{OPERATIONS}/{OPERATION}/reverse",
            json={"operation_id": "transfer-42:reverse", "reason": "sent twice", "requested_by": "transfer-service"},
            headers=AUTH,
        )
        assert reversal.json()["result"] == "POSTED"

        again = _post(client)

        assert again.json() == {**posted, "result": "DUPLICATE", "replayed": True}
        assert _books(client) == UNTOUCHED  # the reversal stands


class TestAskingForAnOperation:
    def test_a_posted_operation_answers_with_the_entry_it_posted(self, client, uow_factory) -> None:
        open_world(uow_factory)
        posted = _posted(client)

        response = _status(client, OPERATION)

        assert response.status_code == 200
        assert response.json() == {**posted, "result": "DUPLICATE", "replayed": True}
        assert _books(client) == TRANSFERRED

    def test_a_refused_operation_answers_with_its_refusal(self, client, uow_factory) -> None:
        open_world(uow_factory)
        refused = _post(client, amount=5_000).json()

        response = _status(client, OPERATION)

        assert response.status_code == 200
        assert response.json() == {**refused, "replayed": True}
        assert response.json()["detail"]  # and it says why

    def test_an_operation_nobody_recorded_is_404(self, client, uow_factory) -> None:
        open_world(uow_factory)

        response = _status(client, "transfer-99:execute")

        assert response.status_code == 404
        assert response.json() == {
            "detail": "operation 'transfer-99:execute' is unknown: nothing was posted under it"
        }

    def test_an_id_that_cannot_be_one_is_422(self, client, uow_factory) -> None:
        open_world(uow_factory)

        response = client.get(f"{OPERATIONS}/bad%20id", headers=AUTH)

        assert response.status_code == 422
        assert "invalid operation id" in response.json()["detail"]


class TestAnAnswerThatNeverArrived:
    """A request whose answer was lost has an unknown outcome. Both ways of
    resolving it — asking under the id, sending the request again — answer
    from the record, and neither posts anything."""

    def test_asking_under_the_id_says_what_became_of_the_request(self, client, uow_factory) -> None:
        open_world(uow_factory)
        _posted(client)  # the ledger committed; the answer never reached the caller

        answer = _status(client, OPERATION).json()

        assert (answer["result"], answer["replayed"]) == ("DUPLICATE", True)
        assert UUID(answer["journal_entry_id"])  # and which entry it posted
        assert _books(client) == TRANSFERRED

    def test_sending_it_again_answers_exactly_what_asking_does(self, client, uow_factory) -> None:
        open_world(uow_factory)
        _posted(client)

        assert _post(client).json() == _status(client, OPERATION).json()
        assert _books(client) == TRANSFERRED

    def test_what_never_arrived_can_simply_be_sent(self, client, uow_factory) -> None:
        open_world(uow_factory)
        assert _status(client, OPERATION).status_code == 404  # nothing is recorded under the id

        assert _post(client).json()["result"] == "POSTED"
        assert _books(client) == TRANSFERRED

    def test_a_caller_that_finds_a_refusal_must_not_keep_sending(self, client, uow_factory) -> None:
        open_world(uow_factory)
        _post(client, amount=5_000)
        _posted(client, {**DISBURSEMENT, "account_reference": str(ALICE)})  # she can afford it now

        found = _status(client, OPERATION).json()
        sent_again = _post(client, amount=5_000).json()

        assert (found["result"], sent_again["result"]) == ("INSUFFICIENT_FUNDS", "INSUFFICIENT_FUNDS")
        assert _books(client) == (6_000, 0, 0, 5_000, 0, 0)


class TestWhatTheLedgerRefusesToBook:
    """An operation that cannot be booked as described is refused outright:
    ``422``, nothing recorded, and the operation id left to the corrected request."""

    def test_a_transfer_between_one_account_and_itself_is_422(self, client, uow_factory) -> None:
        open_world(uow_factory)

        response = _post(client, destination_account_reference=str(ALICE))

        assert response.status_code == 422
        assert "is both where it comes from and where it goes" in response.json()["detail"]
        assert _books(client) == UNTOUCHED
        assert _posted(client)["operation_id"] == OPERATION  # the id was not spent by the refusal

    @pytest.mark.parametrize(
        ("operation", "field", "named"),
        [
            (TRANSFER, "source_account_reference", "CASH"),
            (TRANSFER, "destination_account_reference", "FEE-INCOME"),
            (EXTERNAL_TRANSFER, "source_account_reference", "EXTERNAL-SETTLEMENT"),
            (DISBURSEMENT, "account_reference", "LOANS"),
            (REPAYMENT, "account_reference", "INTEREST-INCOME"),
        ],
        ids=[
            "the cash pays a transfer",
            "the fee income receives one",
            "the settlements in transit pay out",
            "the loans are lent to",
            "the interest income pays a loan back",
        ],
    )
    def test_the_ledgers_own_accounts_are_not_the_callers_to_move(
        self, client, uow_factory, operation, field, named
    ) -> None:
        open_world(uow_factory)

        response = _send(client, {**operation, field: named})

        assert response.status_code == 422
        assert f"account {named!r} is one of the ledger's own accounts" in response.json()["detail"]
        assert _books(client) == UNTOUCHED

    def test_a_repayment_cannot_be_more_interest_than_it_pays(self, client, uow_factory) -> None:
        open_world(uow_factory)
        _posted(client, DISBURSEMENT)

        response = _send(client, {**REPAYMENT, "amount": 100, "interest": 101})

        assert response.status_code == 422
        assert "a repayment of 100 cannot contain 101 of interest" in response.json()["detail"]
        assert _books(client) == (1_000, 5_000, 0, 5_000, 0, 0)
        assert _posted(client, REPAYMENT)["operation_id"] == REPAYMENT["operation_id"]  # the id is still its


class TestRequestsThatCannotBePosted:
    """Refused by the request's shape, before the ledger looks at anything."""

    @pytest.mark.parametrize(
        "changes",
        [
            {"type": "WITHDRAWAL"},
            {"operation_id": "bad id!"},
            {"currency": "USD"},
            {"amount": 0},
            {"amount": -100},
            {"amount": "100"},
            {"amount": 100.5},
            {"amount": True},
            {"fee": -1},
            {"fee": "25"},
            {"source_account_reference": "not a reference!"},
            {"destination_account_reference": ""},
            {"destination_account_reference": "9" * 65},
        ],
        ids=[
            "an operation the ledger does not know",
            "an operation id that cannot be one",
            "a currency the ledger does not keep",
            "no amount",
            "a negative amount",
            "an amount in quotes",
            "a fractional amount",
            "a boolean for an amount",
            "a negative fee",
            "a fee in quotes",
            "a source that cannot be an account",
            "no destination",
            "a destination too long to be an account",
        ],
    )
    def test_it_is_422_and_the_operation_id_is_not_spent(self, client, uow_factory, changes) -> None:
        open_world(uow_factory)

        response = _post(client, **changes)

        assert response.status_code == 422
        assert _books(client) == UNTOUCHED
        assert _posted(client)["operation_id"] == OPERATION  # nothing was recorded under the id

    @pytest.mark.parametrize(
        "missing",
        ["operation_id", "type", "source_account_reference", "destination_account_reference", "amount"],
    )
    def test_a_transfer_without_what_it_needs_is_422(self, client, uow_factory, missing) -> None:
        open_world(uow_factory)
        incomplete = {field: value for field, value in TRANSFER.items() if field != missing}

        response = _send(client, incomplete)

        assert response.status_code == 422
        assert _books(client) == UNTOUCHED

    def test_a_request_that_says_nothing_is_422(self, client, uow_factory) -> None:
        open_world(uow_factory)

        assert _send(client, {}).status_code == 422
        assert _books(client) == UNTOUCHED

    @pytest.mark.parametrize(
        ("operation", "changes"),
        [
            (EXTERNAL_TRANSFER, {"amount": 0}),
            (EXTERNAL_TRANSFER, {"fee": -1}),
            (DISBURSEMENT, {"amount": 0}),
            (DISBURSEMENT, {"account_reference": "not a reference!"}),
            (REPAYMENT, {"interest": -1}),
            (REPAYMENT, {"interest": "100"}),
            (REPAYMENT, {"amount": "1100"}),
        ],
        ids=[
            "an external transfer of nothing",
            "an external transfer with a negative fee",
            "a loan of nothing",
            "a loan to what cannot be an account",
            "a repayment with negative interest",
            "an interest in quotes",
            "a repayment amount in quotes",
        ],
    )
    def test_every_operation_is_asked_for_what_it_needs(self, client, uow_factory, operation, changes) -> None:
        open_world(uow_factory)

        response = _send(client, {**operation, **changes})

        assert response.status_code == 422
        assert _books(client) == UNTOUCHED


class TestTheDocumentedContract:
    def test_the_api_document_describes_posting_an_operation(self, client) -> None:
        document = client.get("/openapi.json").json()
        schemas = document["components"]["schemas"]
        posting = document["paths"][OPERATIONS]["post"]
        asking = document["paths"][f"{OPERATIONS}/{{operation_id}}"]["get"]

        assert posting["tags"] == asking["tags"] == ["operations"]
        # One request body; ``type`` tells the four operations apart.
        body = posting["requestBody"]["content"]["application/json"]["schema"]
        assert body["discriminator"]["propertyName"] == "type"
        assert [member["$ref"].rsplit("/", 1)[-1] for member in body["oneOf"]] == list(REQUESTS)
        for name, (kind, _) in REQUESTS.items():
            properties = schemas[name]["properties"]
            assert properties["type"]["const"] == kind
            assert properties["currency"]["const"] == "IRR"
            assert properties["amount"]["type"] == "integer"
            assert properties["amount"]["exclusiveMinimum"] == 0
            assert properties["operation_id"]["pattern"] == OPERATION_ID_PATTERN
            assert set(schemas[name]["required"]) >= {"operation_id", "type", "amount"}

    def test_every_operation_is_answered_the_same_way(self, client) -> None:
        document = client.get("/openapi.json").json()
        schemas = document["components"]["schemas"]
        paths = document["paths"]

        result = schemas["OperationResultRead"]
        assert set(result["properties"]) == {"operation_id", "result", "journal_entry_id", "detail", "replayed"}
        assert schemas["PostingVerdict"]["enum"] == [
            "POSTED",
            "DUPLICATE",
            "INSUFFICIENT_FUNDS",
            "ACCOUNT_INELIGIBLE",
        ]
        for path, method in (
            (OPERATIONS, "post"),
            (f"{OPERATIONS}/{{operation_id}}", "get"),
            (f"{OPERATIONS}/{{operation_id}}/reverse", "post"),
            (f"{OPERATIONS}/{{operation_id}}/adjust", "post"),
        ):
            answers = paths[path][method]["responses"]
            assert answers["200"]["content"]["application/json"]["schema"] == {
                "$ref": "#/components/schemas/OperationResultRead"
            }
