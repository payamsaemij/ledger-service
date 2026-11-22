"""AccountReference validation — shape only, ownership stays outside."""

import pytest

from app.domain.ledger import AccountReference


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
