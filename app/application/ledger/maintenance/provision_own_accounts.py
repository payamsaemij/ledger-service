"""Provisioning the ledger's own accounts — what every other account is posted against.

Cash, loans, settlements in transit, fee income and interest income are the
ledger's own accounts. Account Service's events open the accounts behind
bank accounts; these five are opened here, because nothing else opens them
and the first posting that moves them must find them there.

The use case provisions whichever of them is missing and leaves the rest
alone, so it is safe at every start and on several instances starting at
once. It finds them through the domain (``own_accounts`` under the default
chart); an account the ledger stops owning is not removed here, because the
journal may still refer to it.
"""

from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import LedgerAccount, default_chart, own_accounts


class ProvisionOwnAccountsHandler:
    """Opens the ledger's own accounts that are missing; returns the ones it opened."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(self) -> tuple[LedgerAccount, ...]:
        created = []
        with self._uow as uow:
            for reference in own_accounts():
                account = LedgerAccount.provision(reference, default_chart())
                if uow.accounts.add_if_absent(account):
                    created.append(account)
            if created:
                uow.commit()
            else:
                uow.rollback()
        return tuple(created)
