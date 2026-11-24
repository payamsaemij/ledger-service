"""Compatibility imports: the posting use case and what every operation answers.

The use case lives in ``commands.post_journal``; the verdict and the result
it shares with the reversal and the adjustment live in ``posting``. This
module only keeps the imports that worked before they were split working.
"""

from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.posting import PostingResult, PostingVerdict

__all__ = [
    "PostJournalCommand",
    "PostJournalHandler",
    "PostingResult",
    "PostingVerdict",
]
