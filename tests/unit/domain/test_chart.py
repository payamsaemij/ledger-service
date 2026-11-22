"""Chart construction rules and the subledger->control mapping."""

import pytest

from app.domain.ledger import (
    CASH_CONTROL,
    CUSTOMER_DEPOSITS_CONTROL,
    EXTERNAL_RAIL_CONTROL,
    FEE_INCOME_CONTROL,
    AccountClassification,
    AccountReference,
    ChartAccount,
    ChartError,
    ChartOfAccounts,
    InactiveChartAccountError,
    UnknownChartAccountError,
    default_chart,
)


def test_default_chart_builds_and_looks_up() -> None:
    chart = default_chart()
    assert chart.require(CUSTOMER_DEPOSITS_CONTROL).classification \
        is AccountClassification.LIABILITY
    assert chart.get("9999") is None


def test_deposits_and_settlements_are_credit_normal() -> None:
    # Both are obligations: deposits are owed to customers; external
    # settlements in transit are owed to the rail until they settle.
    chart = default_chart()
    assert chart.require(CUSTOMER_DEPOSITS_CONTROL).classification.normal_balance.value == "CREDIT"
    assert chart.require(EXTERNAL_RAIL_CONTROL).classification.normal_balance.value == "CREDIT"


def test_control_for_customer_deposit_subledger() -> None:
    chart = default_chart()
    control = chart.control_for(AccountReference("901019700101123456"))
    assert control.code == CUSTOMER_DEPOSITS_CONTROL


def test_control_for_pseudo_accounts() -> None:
    chart = default_chart()
    assert chart.control_for(AccountReference.fee_income()).code == FEE_INCOME_CONTROL
    assert chart.control_for(AccountReference.external_settlement()).code == EXTERNAL_RAIL_CONTROL
    cash = chart.control_for(AccountReference.cash())
    assert cash.code == CASH_CONTROL
    # The bank's own cash is an asset: it grows by debit.
    assert cash.classification.normal_balance.value == "DEBIT"


def test_duplicate_codes_rejected() -> None:
    dup = ChartAccount("2100", "One", AccountClassification.LIABILITY)
    with pytest.raises(ChartError, match="duplicate"):
        ChartOfAccounts(
            (
                dup,
                ChartAccount("2100", "Two", AccountClassification.LIABILITY),
            )
        )


def test_unknown_parent_rejected() -> None:
    with pytest.raises(ChartError, match="unknown parent"):
        ChartOfAccounts(
            (
                ChartAccount(
                    "2101",
                    "Bad child",
                    AccountClassification.LIABILITY,
                    parent_code="2999",
                ),
            )
        )


def test_classification_mismatch_with_parent_rejected() -> None:
    with pytest.raises(ChartError, match="parent's"):
        ChartOfAccounts(
            (
                ChartAccount("1000", "Assets", AccountClassification.ASSET),
                ChartAccount(
                    "1100",
                    "Income child under asset parent",
                    AccountClassification.INCOME,
                    parent_code="1000",
                ),
            )
        )


def test_invalid_code_shapes_rejected() -> None:
    with pytest.raises(ChartError, match="invalid chart code"):
        ChartAccount("99x", "Weird", AccountClassification.EXPENSE)
    with pytest.raises(ChartError, match="own parent"):
        ChartAccount(
            "1100",
            "Own parent",
            AccountClassification.ASSET,
            parent_code="1100",
        )


def test_retiring_keeps_the_code_but_blocks_postings() -> None:
    chart = default_chart().with_retired(FEE_INCOME_CONTROL)
    assert chart.require(FEE_INCOME_CONTROL).is_active is False
    with pytest.raises(InactiveChartAccountError):
        chart.require_active(FEE_INCOME_CONTROL)
    with pytest.raises(InactiveChartAccountError):
        chart.control_for(AccountReference.fee_income())
    with pytest.raises(UnknownChartAccountError):
        chart.require("4999")
