"""AccountReference validation — shape only, ownership stays outside."""

import pytest

from app.domain.ledger import AccountReference, own_accounts


def test_accepts_in_bank_account_number() -> None:
    assert AccountReference("901019700101123456").value == "901019700101123456"


def test_accepts_and_classifies_pseudo_accounts() -> None:
    assert AccountReference.fee_income().is_pseudo()
    assert AccountReference.external_settlement().is_pseudo()
    assert not AccountReference("901019700101123456").is_pseudo()


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "lower",
        "with space",
        "-leading-dash",
        "a" * 65,
        "9010/123",
    ],
)
def test_rejects_malformed_references(bad: str) -> None:
    with pytest.raises(ValueError, match="invalid account reference"):
        AccountReference(bad)


def test_cash_is_one_of_the_ledger_own_accounts() -> None:
    assert AccountReference.cash().is_pseudo()


def test_the_ledger_own_accounts_are_listed_once_in_the_order_of_the_chart() -> None:
    assert own_accounts() == (
        AccountReference.cash(),
        AccountReference.loans(),
        AccountReference.external_settlement(),
        AccountReference.fee_income(),
        AccountReference.interest_income(),
    )
    assert all(reference.is_pseudo() for reference in own_accounts())
