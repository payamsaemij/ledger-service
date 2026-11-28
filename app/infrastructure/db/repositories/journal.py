"""The journal repository: entries, and the statement pages read from them."""

from uuid import UUID

from sqlalchemy import and_, exists, func, select, true
from sqlalchemy.orm import Session

from app.domain.ledger.journal.journal import JournalEntry
from app.domain.ledger.journal.statement import StatementKey, StatementLine, StatementSlice
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.currency import Currency
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money
from app.domain.ledger.value_objects.operation_id import OperationId
from app.infrastructure.db.mappers.journal import entry_from_model, entry_to_model
from app.infrastructure.db.models.account import LedgerAccountModel
from app.infrastructure.db.models.journal import JournalEntryModel, JournalLineModel
from app.infrastructure.db.repositories.sql import (
    _newest_first,
    _newest_first_of,
    _of_later_entry_than,
    _older_than,
    _signed_amount,
)


class SqlAlchemyJournalEntryRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, entry: JournalEntry) -> None:
        self._session.add(entry_to_model(entry))

    def get(self, entry_id: UUID) -> JournalEntry | None:
        model = self._session.get(JournalEntryModel, entry_id)
        return None if model is None else entry_from_model(model)

    def find_by_operation(self, operation_id: OperationId) -> JournalEntry | None:
        model = self._session.scalar(
            select(JournalEntryModel).where(
                JournalEntryModel.operation_id == str(operation_id)
            )
        )
        return None if model is None else entry_from_model(model)

    def reversal_of(self, entry_id: UUID) -> JournalEntry | None:
        model = self._session.scalar(
            select(JournalEntryModel).where(JournalEntryModel.reverses_entry_id == entry_id)
        )
        return None if model is None else entry_from_model(model)

    def open_adjustments_of(self, entry_id: UUID) -> tuple[JournalEntry, ...]:
        # An adjustment is "open" while no entry reverses it.
        reversal = JournalEntryModel.__table__.alias("reversal")
        still_open = ~exists().where(reversal.c.reverses_entry_id == JournalEntryModel.entry_id)
        models = self._session.scalars(
            select(JournalEntryModel)
            .where(JournalEntryModel.adjusts_entry_id == entry_id, still_open)
            .order_by(JournalEntryModel.posted_at, JournalEntryModel.entry_id)
        )
        return tuple(entry_from_model(model) for model in models)

    def statement_slice(
        self,
        reference: AccountReference,
        *,
        before: StatementKey | None,
        limit: int,
    ) -> StatementSlice:
        """One page of the account's statement, with the balance each entry left.

        The lines and the balances come from ONE statement, so from ONE
        snapshot: a posting that commits while the page is being read can
        never make the page's balances include a line the page does not show.
        """
        account = LedgerAccountModel
        entry = JournalEntryModel
        line = JournalLineModel
        reference_value = str(reference)

        # The page: this account's lines after the cursor, newest first.
        page_query = (
            select(
                line.entry_id,
                line.line_no,
                line.posted_at,
                line.direction,
                line.amount,
                account.currency,
                entry.operation_id,
                entry.reverses_entry_id,
            )
            .join(entry, entry.entry_id == line.entry_id)
            .join(account, account.reference == line.account_reference)
            .where(line.account_reference == reference_value)
            .order_by(*_newest_first(line))
            .limit(limit)
        )
        older_than = _older_than(before)
        if older_than is not None:  # no cursor: the page starts at the top
            page_query = page_query.where(older_than)
        page = page_query.cte("page")

        # The distinct entries on the page.
        entries_on_page = select(page.c.posted_at, page.c.entry_id).distinct().cte("entries_on_page")

        # For each of them, the balance right after its WHOLE entry: the
        # account's balance as of this read, minus the movement of every
        # entry AFTER it (its own other lines are not subtracted: they were
        # applied with it, whether or not they fit on the page).
        balances = (
            select(
                entries_on_page.c.entry_id,
                (account.balance - func.coalesce(func.sum(_signed_amount()), 0)).label("balance"),
            )
            .select_from(account)
            .join(entries_on_page, true())
            .outerjoin(
                line,
                and_(
                    line.account_reference == account.reference,
                    _of_later_entry_than(entries_on_page.c.posted_at, entries_on_page.c.entry_id),
                ),
            )
            .where(account.reference == reference_value)
            .group_by(entries_on_page.c.entry_id, account.balance)
            .cte("balances")
        )
        # ONE statement: every line of the page together with the balance
        # its whole entry left behind.
        rows = self._session.execute(
            select(
                page.c.entry_id,
                page.c.line_no,
                page.c.posted_at,
                page.c.direction,
                page.c.amount,
                page.c.currency,
                page.c.operation_id,
                page.c.reverses_entry_id,
                balances.c.balance,
            )
            # Inner join: a balance exists exactly for every entry on the page.
            .join(balances, balances.c.entry_id == page.c.entry_id)
            .order_by(*_newest_first_of(page))
        ).all()
        return StatementSlice(
            lines=tuple(
                StatementLine(
                    entry_id=row.entry_id,
                    line_no=row.line_no,
                    posted_at=row.posted_at,
                    operation_id=OperationId(row.operation_id),
                    account=reference,
                    direction=Direction(row.direction),
                    amount=Money(row.amount, Currency(row.currency)),
                    reverses_entry_id=row.reverses_entry_id,
                )
                for row in rows
            ),
            balance_after={row.entry_id: int(row.balance) for row in rows},
        )
