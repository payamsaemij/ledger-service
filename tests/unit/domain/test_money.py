"""Money value object rules — pure unit tests, no infrastructure."""

import pytest

from app.domain.ledger import Currency, Money


def _irr(amount: int) -> Money:
    return Money(amount, Currency.IRR)


def test_money_is_equal_by_value() -> None:
    assert _irr(5_000_000) == Money(5_000_000, Currency.IRR)
    assert _irr(5_000_000) != _irr(4_999_999)


def test_money_is_immutable() -> None:
    money = _irr(100)
    with pytest.raises(AttributeError):
        money.amount = 200  # type: ignore[misc]


def test_money_rejects_float() -> None:
    with pytest.raises(TypeError, match="int in minor units"):
        Money(100.5, Currency.IRR)  # type: ignore[arg-type]


def test_money_rejects_bool() -> None:
    with pytest.raises(TypeError, match="int in minor units"):
        Money(True, Currency.IRR)  # type: ignore[arg-type]


def test_money_rejects_negative() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        Money(-1, Currency.IRR)


def test_add_and_subtract_stay_in_currency() -> None:
    assert _irr(100).add(_irr(50)) == _irr(150)
    assert _irr(100).subtract(_irr(40)) == _irr(60)


def test_subtract_never_goes_negative() -> None:
    with pytest.raises(ValueError, match="negative"):
        _irr(10).subtract(_irr(11))


def test_zero_and_positive_helpers() -> None:
    assert Money.zero(Currency.IRR).is_zero()
    assert not _irr(1).is_zero()
    assert _irr(1).is_positive()
    assert not _irr(0).is_positive()


def test_str_is_amount_and_code() -> None:
    assert str(_irr(5000)) == "5000 IRR"
