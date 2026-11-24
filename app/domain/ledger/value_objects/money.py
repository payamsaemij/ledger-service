"""Money — the platform's canonical monetary value object.

Rules (the no-float constraint, platform-wide):
- integer minor units only (Rials); floats and bools are rejected loudly
- non-negative: Money is a quantity of funds; a signed movement is the
  journal's direction × Money, never a negative Money
- currency is explicit and must match across arithmetic
"""

from dataclasses import dataclass
from typing import Self

from app.domain.ledger.value_objects.currency import Currency


@dataclass(frozen=True, slots=True)
class Money:
    """A non-negative amount in a currency, in integer minor units."""

    amount: int
    currency: Currency

    def __post_init__(self) -> None:
        # bool is a subclass of int — without this guard, True would
        # silently mean "1 Rial".
        if isinstance(self.amount, bool) or not isinstance(self.amount, int):
            raise TypeError(
                "Money amount must be an int in minor units, got "
                f"{type(self.amount).__name__}"
            )
        if self.amount < 0:
            raise ValueError(f"Money amount must be non-negative, got {self.amount}")

    @classmethod
    def zero(cls, currency: Currency) -> Self:
        return cls(0, currency)

    def is_zero(self) -> bool:
        return self.amount == 0

    def is_positive(self) -> bool:
        return self.amount > 0

    def add(self, other: Self) -> Self:
        self._require_same_currency(other, "add")
        return Money(self.amount + other.amount, self.currency)

    def subtract(self, other: Self) -> Self:
        self._require_same_currency(other, "subtract")
        result = self.amount - other.amount
        if result < 0:
            raise ValueError(
                f"Money subtraction would go negative: {self.amount} - "
                f"{other.amount} {self.currency.value}"
            )
        return Money(result, self.currency)

    def _require_same_currency(self, other: Self, operation: str) -> None:
        if other.currency is not self.currency:
            raise ValueError(
                f"cannot {operation} {self.currency.value} and "
                f"{other.currency.value}; cross-currency arithmetic requires"
                " an FX workflow"
            )

    def __str__(self) -> str:
        return f"{self.amount} {self.currency.value}"