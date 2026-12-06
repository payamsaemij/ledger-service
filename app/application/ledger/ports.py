"""Ports the use cases depend on (implemented since Issue 7).

The domain defines the repositories; the application layer adds the
transaction boundary they all share (``UnitOfWork``) — which also opens
the three event ports that must be written in the same transaction as the
change they belong to; those, and the publisher's, are defined with the
event use cases in ``app.application.ledger.events.ports``.

Reconciliation asks questions that reach across every table of the ledger
at once, so it has a port of its own (``ReconciliationQueries``): read-only,
one question at a time, locking nothing.

What the ledger counts of the answers it gave is told to a third
(``PostingMetrics``): never read back, and never able to change an answer.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, Self
from uuid import UUID

from app.application.ledger.events.ports import (
    DeferredAccountEvents,
    EventRecorder,
    ProcessedEventLog,
)

# Re-exported: these two errors were defined here until the application got
# its own ``exceptions`` module, and the unit of work's contract raises them.
from app.application.ledger.exceptions import (
    ConcurrentUpdateError,
    OperationAlreadyRecordedError,
)
from app.domain.ledger.accounts.repository import LedgerAccountRepository
from app.domain.ledger.journal.repository import (
    JournalEntryRepository,
    PostingOperationRepository,
)
from app.domain.ledger.reservations.repository import ReservationRepository
from app.domain.ledger.value_objects.account_reference import AccountReference


class UnitOfWork(Protocol):
    """Transaction boundary of a posting.

    The repositories and the event ports exist only after ``__enter__``;
    resolve them inside the with-block, never from a unit of work that has
    exited. Whatever is staged is written together or not at all.
    """

    accounts: LedgerAccountRepository
    journal: JournalEntryRepository
    operations: PostingOperationRepository
    reservations: ReservationRepository
    events: EventRecorder
    inbox: ProcessedEventLog
    deferred: DeferredAccountEvents

    def __enter__(self) -> Self: ...

    def __exit__(self, exc_type, exc_val, exc_tb) -> None: ...

    def flush(self) -> None:
        """Send what is staged to the database without committing it.

        The transaction stays open: the writes are invisible to everyone
        else and the locks are held until commit or rollback.
        """
        ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

@dataclass(frozen=True, slots=True)
class ProjectionGap:
    """One account whose stored projections disagree with what they are the projections of.

    A gap is listed once, with both pairs of numbers; which of them
    disagrees is for the reconciliation to say.
    """

    account: AccountReference
    #: The stored ``balance``, and the net of the account's journal lines.
    balance: int
    per_journal: int
    #: The stored ``reserved``, and the sum of the account's ACTIVE holds.
    reserved: int
    per_reservations: int
    min_balance: int


@dataclass(frozen=True, slots=True)
class UnbalancedEntry:
    """One journal entry whose debits and credits do not add up to the same amount."""

    entry_id: UUID
    operation_id: str
    debits: int
    credits: int


@dataclass(frozen=True, slots=True)
class OperationLinkGaps:
    """Journal entries and posting operations that do not belong to each other.

    An entry is written with its operation record, in one transaction: the
    record says which entry the operation posted, and the entry says which
    operation posted it. Anything else means an operation was recorded
    twice, or its entry stands alone.
    """

    entries_without_operation: tuple[UUID, ...]
    operations_pointing_elsewhere: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProvisioningGaps:
    """Bank accounts and the ledger's announcements of them that do not match.

    Each bank account the ledger holds is announced exactly once as
    ``ledger.account.provisioned``: that is how Account Service learns its
    account can be posted to.
    """

    held_not_announced: tuple[UUID, ...]
    announced_not_held: tuple[UUID, ...]
    announced_more_than_once: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class TrialGap:
    """A currency in which the ledger's accounts do not add up to zero.

    A debit-normal balance is what the ledger holds or is owed, a
    credit-normal one what it owes or has earned: the two sides must cancel
    out. This is the accounting equation, checked on the stored balances.
    """

    currency: str
    difference: int


@dataclass(frozen=True, slots=True)
class Backlogs:
    """What waits to be delivered or applied, and since when."""

    outbox_pending: int
    outbox_pending_since: datetime | None
    outbox_abandoned: int
    #: By why the messages were given up on.
    dead_letters_waiting: Mapping[str, int]
    dead_letters_waiting_since: datetime | None
    deferred_waiting: int
    deferred_waiting_since: datetime | None


@dataclass(frozen=True, slots=True)
class InTransit:
    """Money sent out through a payment rail and not settled by it yet.

    Nothing in the ledger settles it: the rail is not integrated. The
    amount is what a settlement report from the rail will be held against.
    """

    balance: int
    #: External transfers posted, all of them: nothing marks one as settled.
    transfers: int


@dataclass(frozen=True, slots=True)
class LedgerCounts:
    """How much of everything the ledger holds: the size of what was reconciled."""

    accounts: int
    journal_entries: int
    journal_lines: int
    #: By outcome: ``POSTED``, or the reason it was refused.
    posting_operations: Mapping[str, int]
    #: By status.
    reservations: Mapping[str, int]
    dead_letters_replayed: int
    outbox_published_after_retry: int


class ReconciliationQueries(Protocol):
    """What reconciliation asks of the ledger's records.

    Every question is read-only and takes no lock: reconciliation must
    never hold a posting up, and never changes anything it looks at. Each
    question is one statement, so no answer mixes what was true before a
    change with what was true after it.
    """

    def projection_gaps(self) -> tuple[ProjectionGap, ...]:
        """Every account whose stored ``balance`` or ``reserved`` disagrees with
        its source, with both pairs of numbers.

        The floor is not asked about here: a row whose own numbers put it
        below its floor cannot be stored, so wherever the sources put an
        account below its floor its projections disagree too — and the
        reconciliation judges the floor from the numbers this returns.
        """
        ...

    def unbalanced_entries(self) -> tuple[UnbalancedEntry, ...]:
        """Every entry whose lines do not balance, entry without lines included."""
        ...

    def operation_link_gaps(self) -> OperationLinkGaps: ...

    def reservations_without_trace(self) -> tuple[UUID, ...]:
        """Holds whose audit trail does not end where the hold is."""

    def provisioning_gaps(self) -> ProvisioningGaps: ...

    def trial_balance(self) -> tuple[TrialGap, ...]:
        """The currencies in which the stored balances do not cancel out."""
        ...

    def backlogs(self) -> Backlogs: ...

    def in_transit(self) -> InTransit: ...

    def counts(self) -> LedgerCounts: ...


class PostingMetrics(Protocol):
    """What the ledger counts of the postings it answers.

    Told once for every operation a write use case answers, once its answer
    is final: the outcome was committed, or it was read from the record of an
    earlier request. Never told for a request that raised — nothing was
    recorded for it, and what the ledger refused before recording is the
    request log's to say. What keeps the count must not raise: a posting is
    answered whatever its counter did.
    """

    def counted(self, outcome: str) -> None:
        """One more operation answered with ``outcome`` — a value of
        ``PostingVerdict``, or ``DUPLICATE`` for a request answered from the
        record of an earlier one."""
        ...


__all__ = [
    "Backlogs",
    "ConcurrentUpdateError",
    "InTransit",
    "LedgerCounts",
    "OperationAlreadyRecordedError",
    "OperationLinkGaps",
    "PostingMetrics",
    "ProjectionGap",
    "ProvisioningGaps",
    "ReconciliationQueries",
    "TrialGap",
    "UnitOfWork",
    "UnbalancedEntry",
]
