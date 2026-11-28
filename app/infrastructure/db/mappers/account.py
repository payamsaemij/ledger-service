"""Ledger accounts: domain object to ORM row and back."""

from app.domain.ledger.accounts.account import LedgerAccount, LedgerAccountStatus
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.currency import Currency
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money
from app.infrastructure.db.models.account import LedgerAccountModel


def account_values(account: LedgerAccount) -> dict[str, object]:
    """The columns an account fills when the ledger stores it.

    Everything else on its row is the database's own (the optimistic
    version, the timestamps). Both ways of storing an account — the ORM's
    insert and the insert-if-absent of provisioning — take them from here,
    so they can never store different things.
    """
    return {
        "reference": str(account.reference),
        "control_code": account.control_code,
        "normal_balance": account.normal_balance.value,
        "currency": account.currency.value,
        "balance": account.balance.amount,
        "reserved": account.reserved.amount,
        "min_balance": account.min_balance.amount,
        "status": account.status.value,
        "bank_account_id": account.bank_account_id,
        "status_changed_at": account.status_changed_at,
    }


def account_to_model(account: LedgerAccount) -> LedgerAccountModel:
    return LedgerAccountModel(**account_values(account))


def account_from_model(model: LedgerAccountModel) -> LedgerAccount:
    currency = Currency(model.currency)
    return LedgerAccount(
        reference=AccountReference(model.reference),
        control_code=model.control_code,
        # The normal balance is whatever the account was provisioned with:
        # a later reclassification of its control account never rewrites
        # the meaning of the history posted under the old one.
        normal_balance=Direction(model.normal_balance),
        currency=currency,
        balance=Money(model.balance, currency),
        reserved=Money(model.reserved, currency),
        min_balance=Money(model.min_balance, currency),
        status=LedgerAccountStatus(model.status),
        bank_account_id=model.bank_account_id,
        status_changed_at=model.status_changed_at,
    )
