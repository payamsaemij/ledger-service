"""AccountReference — how the ledger names financial accounts.

A reference is either an in-bank account number (18 digits, owned and
given meaning by Account Service) or one of the ledger's pseudo accounts.
The ledger validates the SHAPE only; ownership and meaning stay outside
this bounded context.
"""

import re
from dataclasses import dataclass
from typing import Self

#: Uppercase alphanumeric with '-' and '_' separators, 1..64 chars.
_ACCOUNT_REF_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,63}$")


@dataclass(frozen=True, slots=True)
class AccountReference:
    """The financial account identifier as the ledger sees it."""

    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not _ACCOUNT_REF_PATTERN.fullmatch(
            self.value
        ):
            raise ValueError(
                f"invalid account reference {self.value!r}: expected 1-64 chars"
                " of A-Z, 0-9, '-' or '_' (starting alphanumeric)"
            )

    @classmethod
    def fee_income(cls) -> Self:
        """Where posting fees land."""
        return cls("FEE-INCOME")

    @classmethod
    def external_settlement(cls) -> Self:
        """Where external (rail) legs park until settlement."""
        return cls("EXTERNAL-SETTLEMENT")

    @classmethod
    def cash(cls) -> Self:
        """The bank's own cash: the asset side of deposits and withdrawals."""
        return cls("CASH")

    def is_pseudo(self) -> bool:
        """Not an in-bank account number: one of the ledger's own accounts."""
        return self.value in ("FEE-INCOME", "EXTERNAL-SETTLEMENT", "CASH")

    def __str__(self) -> str:
        return self.value
