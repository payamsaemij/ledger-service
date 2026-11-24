"""The one rule that turns journal lines into a balance.

Both the online projection (``LedgerAccount.apply_lines``, written in the
same transaction as the posting) and the rebuild from the journal go
through ``net_movement``: there is exactly one definition of what a line
does to an account, so a rebuilt balance can never disagree with the rule
the postings were applied under.
"""

from collections.abc import Iterable

from app.domain.ledger.journal.journal import JournalLine
from app.domain.ledger.value_objects.direction import Direction


def net_movement(normal_balance: Direction, lines: Iterable[JournalLine]) -> int:
    """What a set of lines does, in total, to an account with this normal balance.

    A line on the account's normal side adds its amount; a line on the
    opposite side subtracts it.
    """
    return sum(
        line.amount.amount if line.direction is normal_balance else -line.amount.amount
        for line in lines
    )
