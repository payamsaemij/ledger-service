"""SQLAlchemy implementations of the ledger repositories.

Each repository is bound to ONE session — the one its unit of work opened —
so everything it stages joins that unit of work's transaction. Nothing here
decides when to commit: that is the unit of work's job.

One module per repository, plus ``sql`` for the expressions they share;
this file re-exports the repositories of the aggregates and of the event
tables.
"""

from app.infrastructure.db.repositories.account import SqlAlchemyLedgerAccountRepository
from app.infrastructure.db.repositories.dead_letter_event import SqlAlchemyDeadLetterStore
from app.infrastructure.db.repositories.deferred_account_event import (
    SqlAlchemyDeferredAccountEvents,
)
from app.infrastructure.db.repositories.journal import SqlAlchemyJournalEntryRepository
from app.infrastructure.db.repositories.outbox_event import (
    SqlAlchemyEventOutbox,
    SqlAlchemyEventRecorder,
)
from app.infrastructure.db.repositories.posting_operation import (
    SqlAlchemyPostingOperationRepository,
)
from app.infrastructure.db.repositories.processed_event import (
    SqlAlchemyProcessedEvents,
)
from app.infrastructure.db.repositories.reconciliation import SqlAlchemyReconciliationQueries
from app.infrastructure.db.repositories.reservation import (
    SqlAlchemyReservationRepository,
)

__all__ = [
    "SqlAlchemyDeadLetterStore",
    "SqlAlchemyDeferredAccountEvents",
    "SqlAlchemyEventOutbox",
    "SqlAlchemyEventRecorder",
    "SqlAlchemyJournalEntryRepository",
    "SqlAlchemyLedgerAccountRepository",
    "SqlAlchemyPostingOperationRepository",
    "SqlAlchemyProcessedEvents",
    "SqlAlchemyReconciliationQueries",
    "SqlAlchemyReservationRepository",
]
