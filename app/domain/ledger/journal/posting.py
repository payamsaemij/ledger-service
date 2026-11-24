"""Applying a journal entry to the accounts it touches (domain service).

The operation spans two kinds of aggregate — one entry, several accounts
— and neither may hold a reference to the other, so the rule lives here
as a standalone function instead of on either aggregate: it groups the
entry's lines by account and asks each account to apply its own lines
(the balance invariant stays inside the account). Pure: every account is
returned in a new state, or the whole call fails.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from app.domain.ledger.accounts.account import LedgerAccount
from app.domain.ledger.accounts.exceptions import AccountNotProvisionedError
from app.domain.ledger.journal.journal import JournalEntry, JournalLine
from app.domain.ledger.value_objects.account_reference import AccountReference


@dataclass(frozen=True, slots=True)
class AppliedPosting:
    """A valid entry plus the touched accounts in their resulting states."""

    entry: JournalEntry
    accounts: tuple[LedgerAccount, ...]


def apply_entry(entry: JournalEntry, accounts: Iterable[LedgerAccount]) -> AppliedPosting:
    """Validate an entry against the accounts it touches and compute the result.

    Raises AccountNotProvisionedError when a line references an unknown
    account, or whatever an account's own rules raise (inactive account,
    floor breach). Locking the rows is the repository's job.
    """
    by_reference = {account.reference: account for account in accounts}
    lines_by_account: dict[AccountReference, list[JournalLine]] = defaultdict(list)
    for line in entry.lines:
        if line.account not in by_reference:
            raise AccountNotProvisionedError(str(line.account))
        lines_by_account[line.account].append(line)
    updated = tuple(
        by_reference[reference].apply_lines(lines)
        for reference, lines in lines_by_account.items()
    )
    return AppliedPosting(entry=entry, accounts=updated)
