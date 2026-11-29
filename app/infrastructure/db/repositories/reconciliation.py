"""The questions reconciliation asks of the ledger's records.

``SqlAlchemyReconciliationQueries`` runs each question in a session of its
own: it only reads, and it takes no lock. Each answer comes from one
statement, so it describes the ledger at one instant.

What an account's balance and reserved amount must be is read with the
same queries the projections are rebuilt from (``sql``): reconciliation
compares a projection with exactly what it is repaired from.
"""

from uuid import UUID

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.application.ledger.events.ledger_events import ACCOUNT_PROVISIONED
from app.application.ledger.ports import (
    Backlogs,
    InTransit,
    LedgerCounts,
    OperationLinkGaps,
    ProjectionGap,
    ProvisioningGaps,
    TrialGap,
    UnbalancedEntry,
)
from app.domain.ledger import AccountReference, Direction, PostingKind
from app.infrastructure.db.models.account import LedgerAccountModel
from app.infrastructure.db.models.dead_letter_event import DeadLetterEventModel
from app.infrastructure.db.models.deferred_account_event import DeferredAccountEventModel
from app.infrastructure.db.models.journal import JournalEntryModel, JournalLineModel
from app.infrastructure.db.models.outbox_event import OutboxEventModel
from app.infrastructure.db.models.posting_operation import PostingOperationModel
from app.infrastructure.db.models.reservation import ReservationHistoryModel, ReservationModel
from app.infrastructure.db.repositories.sql import _held_per_account, _net_per_account

POSTED = "POSTED"


class SqlAlchemyReconciliationQueries:
    """Answers reconciliation from the ledger's tables, reading only."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def projection_gaps(self) -> tuple[ProjectionGap, ...]:
        net = _net_per_account().subquery()
        held = _held_per_account().subquery()
        account = LedgerAccountModel
        per_journal = func.coalesce(net.c.net, 0)
        per_reservations = func.coalesce(held.c.held, 0)
        rows = self._read(
            select(
                account.reference,
                account.balance,
                per_journal,
                account.reserved,
                per_reservations,
                account.min_balance,
            )
            .outerjoin(net, net.c.account_reference == account.reference)
            .outerjoin(held, held.c.account_reference == account.reference)
            .where(or_(account.balance != per_journal, account.reserved != per_reservations))
        )
        return tuple(
            ProjectionGap(
                account=AccountReference(reference),
                balance=balance,
                per_journal=int(per_journal),
                reserved=reserved,
                per_reservations=int(per_reservations),
                min_balance=floor,
            )
            for reference, balance, per_journal, reserved, per_reservations, floor in rows
        )

    def unbalanced_entries(self) -> tuple[UnbalancedEntry, ...]:
        line = JournalLineModel
        debits = func.sum(case((line.direction == Direction.DEBIT.value, line.amount), else_=0))
        credits = func.sum(case((line.direction == Direction.CREDIT.value, line.amount), else_=0))
        totals = (
            select(
                line.entry_id.label("entry_id"),
                debits.label("debits"),
                credits.label("credits"),
            )
            .group_by(line.entry_id)
            .subquery()
        )
        entry_debits = func.coalesce(totals.c.debits, 0)
        entry_credits = func.coalesce(totals.c.credits, 0)
        rows = self._read(
            select(
                JournalEntryModel.entry_id,
                JournalEntryModel.operation_id,
                entry_debits,
                entry_credits,
            )
            .outerjoin(totals, totals.c.entry_id == JournalEntryModel.entry_id)
            # The outer join reaches the entries that have no lines at all:
            # both sides read as zero there, so the entry is named by its missing lines.
            .where(or_(totals.c.entry_id.is_(None), entry_debits != entry_credits))
        )
        return tuple(
            UnbalancedEntry(entry_id, operation_id, int(debits), int(credits))
            for entry_id, operation_id, debits, credits in rows
        )

    def operation_link_gaps(self) -> OperationLinkGaps:
        operation = PostingOperationModel
        alone = self._read(
            select(JournalEntryModel.entry_id)
            .outerjoin(operation, operation.operation_id == JournalEntryModel.operation_id)
            .where(operation.operation_id.is_(None))
        )
        elsewhere = self._read(
            select(operation.operation_id)
            .join(JournalEntryModel, JournalEntryModel.entry_id == operation.journal_entry_id)
            .where(JournalEntryModel.operation_id != operation.operation_id)
        )
        return OperationLinkGaps(
            entries_without_operation=tuple(row[0] for row in alone),
            operations_pointing_elsewhere=tuple(row[0] for row in elsewhere),
        )

    def reservations_without_trace(self) -> tuple[UUID, ...]:
        """Holds whose latest change does not record the status and the amount they carry."""
        reservation = ReservationModel
        trace = ReservationHistoryModel
        latest_change_of = (
            select(func.max(trace.changed_at))
            .where(trace.reservation_id == reservation.reservation_id)
            .correlate(reservation)
            .scalar_subquery()
        )
        ends_where_the_hold_is = (
            select(trace.id)
            .where(
                trace.reservation_id == reservation.reservation_id,
                trace.changed_at == latest_change_of,
                trace.to_status == reservation.status,
                trace.amount == reservation.amount,
            )
            .correlate(reservation)
            .exists()
        )
        rows = self._read(select(reservation.reservation_id).where(~ends_where_the_hold_is))
        return tuple(row[0] for row in rows)

    def provisioning_gaps(self) -> ProvisioningGaps:
        account = LedgerAccountModel
        announcement = OutboxEventModel.aggregate_id
        announced = select(announcement).where(
            OutboxEventModel.event_type == ACCOUNT_PROVISIONED,
            announcement == account.bank_account_id,
        )
        held = (
            select(account.bank_account_id).where(account.bank_account_id == announcement).exists()
        )
        # Only what the outbox still covers can be judged: an account older
        # than the oldest announcement kept may have had its own pruned away.
        oldest_announcement_kept = select(func.min(OutboxEventModel.created_at)).scalar_subquery()
        held_not_announced = self._read(
            select(account.bank_account_id).where(
                account.bank_account_id.is_not(None),
                account.created_at >= oldest_announcement_kept,
                ~announced.exists(),
            )
        )
        announced_not_held = self._read(
            select(announcement).where(OutboxEventModel.event_type == ACCOUNT_PROVISIONED, ~held)
        )
        announced_more_than_once = self._read(
            select(announcement)
            .where(OutboxEventModel.event_type == ACCOUNT_PROVISIONED)
            .group_by(announcement)
            .having(func.count() > 1)
        )
        return ProvisioningGaps(
            held_not_announced=tuple(row[0] for row in held_not_announced),
            announced_not_held=tuple(row[0] for row in announced_not_held),
            announced_more_than_once=tuple(row[0] for row in announced_more_than_once),
        )

    def trial_balance(self) -> tuple[TrialGap, ...]:
        account = LedgerAccountModel
        signed = case(
            (account.normal_balance == Direction.DEBIT.value, account.balance),
            else_=-account.balance,
        )
        rows = self._read(
            select(account.currency, func.sum(signed))
            .group_by(account.currency)
            .having(func.sum(signed) != 0)
        )
        return tuple(TrialGap(currency, int(total)) for currency, total in rows)

    def backlogs(self) -> Backlogs:
        outbox = OutboxEventModel
        waiting = (outbox.published_at.is_(None), outbox.abandoned_at.is_(None))
        pending, pending_since = self._read_one(
            select(func.count(), func.min(outbox.created_at)).where(*waiting)
        )
        (abandoned,) = self._read_one(select(func.count()).where(outbox.abandoned_at.is_not(None)))
        dead_letter = DeadLetterEventModel
        not_replayed = dead_letter.replayed_at.is_(None)
        by_failure = dict(
            self._read(
                select(dead_letter.failure, func.count())
                .where(not_replayed)
                .group_by(dead_letter.failure)
            )
        )
        (dead_since,) = self._read_one(select(func.min(dead_letter.failed_at)).where(not_replayed))
        deferred = DeferredAccountEventModel
        not_applied = deferred.applied_at.is_(None)
        deferred_waiting, deferred_since = self._read_one(
            select(func.count(), func.min(deferred.received_at)).where(not_applied)
        )
        return Backlogs(
            outbox_pending=pending,
            outbox_pending_since=pending_since,
            outbox_abandoned=abandoned,
            dead_letters_waiting={failure: int(count) for failure, count in by_failure.items()},
            dead_letters_waiting_since=dead_since,
            deferred_waiting=deferred_waiting,
            deferred_waiting_since=deferred_since,
        )

    def in_transit(self) -> InTransit:
        settled = select(LedgerAccountModel.balance).where(
            LedgerAccountModel.reference == AccountReference.external_settlement().value
        )
        (balance,) = self._read_one(select(func.coalesce(settled.scalar_subquery(), 0)))
        # The transfers themselves, not the corrections of them.
        (transfers,) = self._read_one(
            select(func.count())
            .select_from(JournalEntryModel)
            .where(
                JournalEntryModel.kind == PostingKind.EXTERNAL_TRANSFER.value,
                JournalEntryModel.reverses_entry_id.is_(None),
                JournalEntryModel.adjusts_entry_id.is_(None),
            )
        )
        return InTransit(balance=int(balance), transfers=transfers)

    def counts(self) -> LedgerCounts:
        # One expression, named once: the database must see the same thing in
        # the SELECT list and in the GROUP BY.
        outcome = _outcome_of_operation().label("outcome")
        operations = dict(self._read(select(outcome, func.count()).group_by(outcome)))
        by_status = dict(
            self._read(
                select(ReservationModel.status, func.count()).group_by(ReservationModel.status)
            )
        )
        return LedgerCounts(
            accounts=self._count(LedgerAccountModel),
            journal_entries=self._count(JournalEntryModel),
            journal_lines=self._count(JournalLineModel),
            posting_operations={outcome: int(count) for outcome, count in operations.items()},
            reservations={status: int(count) for status, count in by_status.items()},
            dead_letters_replayed=self._count(
                DeadLetterEventModel, DeadLetterEventModel.replayed_at.is_not(None)
            ),
            outbox_published_after_retry=self._count(
                OutboxEventModel,
                OutboxEventModel.published_at.is_not(None),
                OutboxEventModel.publish_attempts > 0,
            ),
        )

    def _count(self, source, *conditions) -> int:
        (count,) = self._read_one(select(func.count()).select_from(source).where(*conditions))
        return int(count)

    def _read(self, statement) -> list:
        with self._session_factory() as session:
            return list(session.execute(statement).all())

    def _read_one(self, statement) -> tuple:
        with self._session_factory() as session:
            return tuple(session.execute(statement).one())


def _outcome_of_operation():
    return case(
        (PostingOperationModel.rejection_reason.is_(None), POSTED),
        else_=PostingOperationModel.rejection_reason,
    )
