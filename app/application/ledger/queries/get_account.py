"""Reads one account."""

from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import AccountNotProvisionedError, AccountReference, LedgerAccount


class GetAccountHandler:
    """Reads one account."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(self, reference: AccountReference) -> LedgerAccount:
        with self._uow as uow:
            account = uow.accounts.get(reference)
            uow.rollback()
        if account is None:
            raise AccountNotProvisionedError(str(reference))
        return account
