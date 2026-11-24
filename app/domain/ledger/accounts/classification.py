"""Account classifications and their normal balances.

The normal balance is the side that INCREASES an account of this class
(assets grow by debits; liabilities, equity and income grow by credits;
expenses grow by debits). Whether a posting raises or lowers an account
is decided here — never by "debit means money out".
"""

from enum import Enum

from app.domain.ledger.value_objects.direction import Direction


class AccountClassification(str, Enum):
    ASSET = "ASSET"
    LIABILITY = "LIABILITY"
    EQUITY = "EQUITY"
    INCOME = "INCOME"
    EXPENSE = "EXPENSE"

    @property
    def normal_balance(self) -> Direction:
        if self in (AccountClassification.ASSET, AccountClassification.EXPENSE):
            return Direction.DEBIT
        return Direction.CREDIT
