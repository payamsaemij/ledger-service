"""Rebuild-balances use case — keeping the balance projection honest.

``LedgerAccount.balance`` is a projection: a cached answer to "what do
this account's journal lines add up to?", maintained in the same
transaction as every posting so reads never aggregate the journal. The
journal is the source of truth.

This use case closes the loop:
- ``discrepancies`` reports every account whose stored balance is not the
  net of its lines;
- ``rebuild`` repairs exactly those accounts from the journal, and
  returns what it corrected.

It only ever writes the projection. The journal is never touched to make
a balance fit: if the lines of an account add up to a balance that cannot
exist (below its floor), the rebuild fails loudly instead.
"""

from dataclasses import dataclass

from app.application.ledger.ports import UnitOfWork
from app.domain.ledger.account import LedgerAccount
from app.domain.ledger.account_reference import AccountReference
from app.domain.ledger.money import Money


@dataclass(frozen=True, slots=True)
class BalanceDiscrepancy:
    """One account whose projection disagrees with its journal lines."""

    account: AccountReference
    projected: int  # what the stored balance says
    per_journal: int  # what the account's lines add up to


class RebuildBalancesHandler:
    """Verifies the balance projection against the journal, and repairs it."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def discrepancies(self) -> tuple[BalanceDiscrepancy, ...]:
        """Report every disagreement; change nothing."""
        with self._uow as uow:
            _, found = self._compare(uow)
            uow.rollback()
            return found

    def rebuild(self) -> tuple[BalanceDiscrepancy, ...]:
        """Repair every disagreeing account from the journal.

        Accounts that already agree are neither rewritten nor reported.
        """
        with self._uow as uow:
            accounts, found = self._compare(uow)
            for discrepancy in found:
                account = accounts[discrepancy.account]
                uow.accounts.save(
                    account.reproject(Money(discrepancy.per_journal, account.currency))
                )
            if found:
                uow.commit()
            else:
                uow.rollback()
            return found

    def _compare(
        self, uow: UnitOfWork
    ) -> tuple[dict[AccountReference, LedgerAccount], tuple[BalanceDiscrepancy, ...]]:
        """Lock every account, THEN compare each stored balance with its lines.

        The order matters: locking waits for every in-flight posting to
        commit and holds new ones off, so the journal total computed
        afterwards describes exactly the balances being compared.
        """
        references = set(uow.accounts.journal_balances())  # the account list only
        accounts = uow.accounts.get_locked(references)
        per_journal = uow.accounts.journal_balances()
        found = tuple(
            BalanceDiscrepancy(
                account=reference,
                projected=account.balance.amount,
                per_journal=per_journal[reference],
            )
            for reference, account in accounts.items()
            if account.balance.amount != per_journal[reference]
        )
        return accounts, found
