"""Reads an account's balance: what it holds, what holds keep, what is available."""

from dataclasses import dataclass

from app.application.ledger.ports import UnitOfWork
from app.application.ledger.queries.get_account import GetAccountHandler
from app.domain.ledger import AccountReference


@dataclass(frozen=True, slots=True)
class AccountBalance:
    """What an account holds at the moment of the read."""

    account: AccountReference
    currency: str
    balance: int
    reserved: int
    available_balance: int
    status: str


class GetBalanceHandler:
    """Reads an account's balance."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(self, reference: AccountReference) -> AccountBalance:
        account = GetAccountHandler(self._uow).handle(reference)
        return AccountBalance(
            account=account.reference,
            currency=account.currency.value,
            balance=account.balance.amount,
            reserved=account.reserved.amount,
            available_balance=account.available_balance.amount,
            status=account.status.value,
        )
