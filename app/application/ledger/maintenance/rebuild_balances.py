"""Rebuild-balances use case — keeping the balance projection honest.

An account carries two projections, each maintained in the same
transaction as the change that caused it so reads never aggregate anything:
- ``balance`` answers "what do this account's journal lines add up to?";
- ``reserved`` answers "what do its ACTIVE reservations hold in total?".

The journal and the reservations are the sources of truth. This use case
closes the loop:
- ``discrepancies`` reports every account whose stored balance is not the
  net of its lines, or whose stored reserved amount is not the sum of its
  active holds;
- ``rebuild`` repairs exactly those accounts from those sources, and
  returns what it corrected.

It only ever writes the projections. The journal is never touched to make
a balance fit: if the lines of an account add up to a balance that cannot
exist (below its floor), the rebuild fails loudly instead.
"""

from dataclasses import dataclass

from app.application.ledger.ports import UnitOfWork
from app.domain.ledger.accounts.account import LedgerAccount
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.money import Money


@dataclass(frozen=True, slots=True)
class BalanceDiscrepancy:
    """One account whose projections disagree with their sources."""

    account: AccountReference
    projected: int  # what the stored balance says
    per_journal: int  # what the account's lines add up to
    projected_reserved: int = 0  # what the stored reserved amount says
    per_reservations: int = 0  # what the account's active holds add up to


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
                    account.reproject(
                        Money(discrepancy.per_journal, account.currency),
                        Money(discrepancy.per_reservations, account.currency),
                    )
                )
            if found:
                uow.commit()
            else:
                uow.rollback()
            return found

    def _compare(
        self, uow: UnitOfWork
    ) -> tuple[dict[AccountReference, LedgerAccount], tuple[BalanceDiscrepancy, ...]]:
        """Lock every account, THEN compare each stored projection with its source.

        The order matters: locking waits for every in-flight change to
        commit and holds new ones off, so the totals computed afterwards
        describe exactly the projections being compared.
        """
        references = set(uow.accounts.journal_balances())  # the account list only
        accounts = uow.accounts.get_locked(references)
        per_journal = uow.accounts.journal_balances()
        per_reservations = uow.reservations.held_amounts()
        found = tuple(
            BalanceDiscrepancy(
                account=reference,
                projected=account.balance.amount,
                per_journal=per_journal[reference],
                projected_reserved=account.reserved.amount,
                per_reservations=per_reservations.get(reference, 0),
            )
            for reference, account in accounts.items()
            if account.balance.amount != per_journal[reference]
            or account.reserved.amount != per_reservations.get(reference, 0)
        )
        return accounts, found
