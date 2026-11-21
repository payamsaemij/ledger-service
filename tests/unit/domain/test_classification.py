"""Normal-balance rules — the heart of double-entry semantics."""

import pytest

from app.domain.ledger import AccountClassification, Direction


@pytest.mark.parametrize(
    ("classification", "expected"),
    [
        (AccountClassification.ASSET, Direction.DEBIT),
        (AccountClassification.EXPENSE, Direction.DEBIT),
        (AccountClassification.LIABILITY, Direction.CREDIT),
        (AccountClassification.EQUITY, Direction.CREDIT),
        (AccountClassification.INCOME, Direction.CREDIT),
    ],
)
def test_normal_balance_matrix(
    classification: AccountClassification, expected: Direction
) -> None:
    assert classification.normal_balance is expected
