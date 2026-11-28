"""Journal entries and their lines: domain object to ORM rows and back."""

from app.domain.ledger.journal.journal import JournalEntry, JournalLine, PostingKind
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.currency import Currency
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money
from app.domain.ledger.value_objects.operation_id import OperationId
from app.infrastructure.db.models.journal import JournalEntryModel, JournalLineModel


def entry_to_model(entry: JournalEntry) -> JournalEntryModel:
    return JournalEntryModel(
        entry_id=entry.entry_id,
        operation_id=str(entry.operation_id),
        currency=entry.lines[0].amount.currency.value,
        posted_at=entry.posted_at,
        reverses_entry_id=entry.reverses_entry_id,
        adjusts_entry_id=entry.adjusts_entry_id,
        reason=entry.reason,
        requested_by=entry.requested_by,
        kind=entry.kind.value if entry.kind is not None else None,
        lines=[
            JournalLineModel(
                line_no=number,
                entry_id=entry.entry_id,
                posted_at=entry.posted_at,
                account_reference=str(line.account),
                direction=line.direction.value,
                amount=line.amount.amount,
            )
            for number, line in enumerate(entry.lines, start=1)
        ],
    )


def entry_from_model(model: JournalEntryModel) -> JournalEntry:
    currency = Currency(model.currency)
    return JournalEntry(
        entry_id=model.entry_id,
        operation_id=OperationId(model.operation_id),
        lines=tuple(
            JournalLine(
                AccountReference(line.account_reference),
                Direction(line.direction),
                Money(line.amount, currency),
            )
            for line in model.lines
        ),
        posted_at=model.posted_at,
        reverses_entry_id=model.reverses_entry_id,
        adjusts_entry_id=model.adjusts_entry_id,
        reason=model.reason,
        requested_by=model.requested_by,
        kind=PostingKind(model.kind) if model.kind is not None else None,
    )
