import re
from dataclasses import dataclass, replace
from enum import Enum
from typing import Self

from app.domain.ledger.accounts.classification import AccountClassification
from app.domain.ledger.accounts.exceptions import (
    ChartCycleError,
    ChartError,
    InactiveChartAccountError,
    UnknownChartAccountError,
)
from app.domain.ledger.value_objects.account_reference import AccountReference

_CODE_PATTERN = re.compile(r"^[1-5]\d{3}$")

#: Control codes that dynamic (subledger/pseudo) references map onto.
CASH_CONTROL = "1100"
LOANS_CONTROL = "1200"
CUSTOMER_DEPOSITS_CONTROL = "2100"
EXTERNAL_RAIL_CONTROL = "2300"
FEE_INCOME_CONTROL = "4100"
INTEREST_INCOME_CONTROL = "4200"

#: Where each of the ledger's own accounts aggregates to.
_OWN_ACCOUNT_CONTROLS: dict[str, str] = {
    "CASH": CASH_CONTROL,
    "LOANS": LOANS_CONTROL,
    "EXTERNAL-SETTLEMENT": EXTERNAL_RAIL_CONTROL,
    "FEE-INCOME": FEE_INCOME_CONTROL,
    "INTEREST-INCOME": INTEREST_INCOME_CONTROL,
}



class ChartAccountStatus(str, Enum):
    ACTIVE = "ACTIVE"
    RETIRED = "RETIRED"



@dataclass(frozen=True, slots=True)
class ChartAccount:
    code: str
    name: str
    classification: AccountClassification
    status: ChartAccountStatus = ChartAccountStatus.ACTIVE
    parent_code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not _CODE_PATTERN.fullmatch(self.code):
            raise ChartError(
                f"invalid chart code {self.code!r}: expected 4 digits starting 1-5"
            )
        if self.parent_code == self.code:
            raise ChartError(f"chart account {self.code!r} cannot be its own parent")

    @property
    def is_active(self) -> bool:
        return self.status is ChartAccountStatus.ACTIVE

    def retire(self) -> Self:
        return replace(self, status=ChartAccountStatus.RETIRED)


@dataclass(frozen=True, slots=True)
class ChartOfAccounts:

    accounts: tuple[ChartAccount, ...]

    def __post_init__(self) -> None:
        by_code = {account.code: account for account in self.accounts}
        if len(by_code) != len(self.accounts):
            raise ChartError("chart contains duplicate codes")
        for account in self.accounts:
            if account.parent_code is None:
                continue
            parent = by_code.get(account.parent_code)
            if parent is None:
                raise ChartError(
                    f"chart account {account.code!r} references unknown parent"
                    f" {account.parent_code!r}"
                )
            if parent.classification is not account.classification:
                raise ChartError(
                    f"chart account {account.code!r} must share its parent's"
                    " classification"
                )
            self._require_acyclic(account, by_code)
    @staticmethod
    def _require_acyclic(
        account: ChartAccount, by_code: dict[str, ChartAccount]
    ) -> None:
        seen: set[str] = set()
        current: ChartAccount | None = account
        while current is not None:
            if current.code in seen:
                raise ChartCycleError(account.code)
            seen.add(current.code)
            current = (
                by_code.get(current.parent_code) if current.parent_code else None
            )

    def get(self, code: str) -> ChartAccount | None:
        for account in self.accounts:
            if account.code == code:
                return account
        return None

    def require(self, code: str) -> ChartAccount:
        account = self.get(code)
        if account is None:
            raise UnknownChartAccountError(code)
        return account

    def require_active(self, code: str) -> ChartAccount:
        account = self.require(code)
        if not account.is_active:
            raise InactiveChartAccountError(code)
        return account

    def with_retired(self, code: str) -> Self:
        """A new chart with this account retired (history keeps the code)."""
        retired = self.require(code).retire()
        accounts = tuple(
            retired if account.code == code else account for account in self.accounts
        )
        return ChartOfAccounts(accounts=accounts)

    def control_for(self, reference: AccountReference) -> ChartAccount:
        """The control account a dynamic reference aggregates into.

        Customer subledger accounts (in-bank numbers) aggregate into the
        deposits control; the ledger's own accounts map to their own controls.
        """
        if reference.is_pseudo():
            return self.require_active(_OWN_ACCOUNT_CONTROLS[str(reference)])
        return self.require_active(CUSTOMER_DEPOSITS_CONTROL)


def default_chart() -> ChartOfAccounts:
    """The v1 platform chart (control-level, seeded/owned by the domain)."""
    return ChartOfAccounts(
        accounts=(
            ChartAccount("1000", "Assets", AccountClassification.ASSET),
            ChartAccount(
                "1100",
                "Cash and Due from Banks",
                AccountClassification.ASSET,
                parent_code="1000",
            ),
            ChartAccount(
                LOANS_CONTROL,
                "Loans and Advances to Customers",
                AccountClassification.ASSET,
                parent_code="1000",
            ),
            ChartAccount("2000", "Liabilities", AccountClassification.LIABILITY),
            ChartAccount(
                CUSTOMER_DEPOSITS_CONTROL,
                "Customer Deposits Control",
                AccountClassification.LIABILITY,
                parent_code="2000",
            ),
            ChartAccount(
                EXTERNAL_RAIL_CONTROL,
                "External Settlements in Transit",
                AccountClassification.LIABILITY,
                parent_code="2000",
            ),
            ChartAccount("3000", "Equity", AccountClassification.EQUITY),
            ChartAccount("4000", "Income", AccountClassification.INCOME),
            ChartAccount(
                FEE_INCOME_CONTROL,
                "Fee Income",
                AccountClassification.INCOME,
                parent_code="4000",
            ),
            ChartAccount(
                INTEREST_INCOME_CONTROL,
                "Interest Income",
                AccountClassification.INCOME,
                parent_code="4000",
            ),
            ChartAccount("5000", "Expenses", AccountClassification.EXPENSE),
        )
    )
