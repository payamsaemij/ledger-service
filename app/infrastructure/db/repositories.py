"""SQLAlchemy implementations of the ledger repositories.

Each repository is bound to ONE session — the one its unit of work opened —
so everything it stages joins that unit of work's transaction. Nothing here
decides when to commit: that is the unit of work's job.
"""

from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, ColumnElement, and_, case, func, or_, select, true
from sqlalchemy.orm import Session

from app.domain.ledger.accounts.account import LedgerAccount
from app.domain.ledger.journal.journal import JournalEntry
from app.domain.ledger.journal.posting_operation import PostingOperation
from app.domain.ledger.journal.statement import StatementKey, StatementLine, StatementSlice
from app.domain.ledger.reservations.reservation import (
    Reservation,
    ReservationChange,
    ReservationStatus,
)
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.currency import Currency
from app.domain.ledger.value_objects.direction import Direction
from app.domain.ledger.value_objects.money import Money
from app.domain.ledger.value_objects.operation_id import OperationId
from app.infrastructure.db.mappers import (
    account_from_model,
    account_to_model,
    apply_reservation,
    change_to_model,
    entry_from_model,
    entry_to_model,
    operation_from_model,
    operation_to_model,
    reservation_from_model,
    reservation_to_model,
)
from app.infrastructure.db.models.account import LedgerAccountModel
from app.infrastructure.db.models.journal import JournalEntryModel, JournalLineModel
from app.infrastructure.db.models.posting_operation import PostingOperationModel
from app.infrastructure.db.models.reservation import (
    ReservationModel,
)


def _signed_amount():
    """What a journal line does to its account, as a signed number.

    The SQL mirror of the domain's ``net_movement``: a line on the account's
    normal side adds its amount, a line on the other side subtracts it.
    Every aggregate over lines goes through this ONE expression, in a query
    that joins the line to its account row.
    """
    return case(
        (
            JournalLineModel.direction == LedgerAccountModel.normal_balance,
            JournalLineModel.amount,
        ),
        else_=-JournalLineModel.amount,
    )


def _older_than(key: StatementKey | None) -> ColumnElement[bool] | None:
    """The lines that come AFTER ``key`` in the statement (strictly older).

    Spelled out per column instead of one row comparison: each form keeps
    the statement index's column order, so reading a page stays a range
    scan of that index. ``None`` means "from the top": no condition at all.
    """
    if key is None:
        return None
    posted_at, entry_id, line_no = key
    return or_(
        JournalLineModel.posted_at < posted_at,
        and_(
            JournalLineModel.posted_at == posted_at,
            or_(
                JournalLineModel.entry_id < entry_id,
                and_(
                    JournalLineModel.entry_id == entry_id,
                    JournalLineModel.line_no < line_no,
                ),
            ),
        ),
    )


def _of_later_entry_than(posted_at: datetime, entry_id: UUID) -> ColumnElement[bool]:
    """The lines of the ENTRIES that come after a given entry.

    A line is left with the balance after its WHOLE entry (an entry's lines
    are applied together, netted), so the movement to subtract from the
    account's current balance is that of later entries only.
    """
    return or_(
        JournalLineModel.posted_at > posted_at,
        and_(
            JournalLineModel.posted_at == posted_at,
            JournalLineModel.entry_id > entry_id,
        ),
    )


def _newest_first(line=JournalLineModel):
    """Statement order over a journal line's own key columns."""
    return (line.posted_at.desc(), line.entry_id.desc(), line.line_no.desc())


def _newest_first_of(source):
    """Statement order over an already-selected set of statement columns."""
    return (source.c.posted_at.desc(), source.c.entry_id.desc(), source.c.line_no.desc())


class SqlAlchemyLedgerAccountRepository:
    def __init__(self, session: Session) -> None:
        self._session = session
        # The session's identity map holds only WEAK references: a model no
        # one references is garbage-collected at once, and a later lookup
        # would quietly re-read the row. Keeping every model this unit of
        # work loaded (or added) is what makes "the version WE saw" survive
        # until the write — without it a save based on an out-of-date read
        # would re-read the row and overwrite it instead of being refused.
        self._loaded: dict[str, LedgerAccountModel] = {}

    def add(self, account: LedgerAccount) -> None:
        model = account_to_model(account)
        self._loaded[model.reference] = model
        self._session.add(model)

    def get(self, reference: AccountReference) -> LedgerAccount | None:
        model = self._session.get(LedgerAccountModel, str(reference))
        if model is None:
            return None
        self._loaded[model.reference] = model
        return account_from_model(model)

    def get_locked(
        self, references: Collection[AccountReference]
    ) -> dict[AccountReference, LedgerAccount]:
        keys = [str(reference) for reference in references]
        if not keys:
            return {}
        models = self._session.scalars(
            select(LedgerAccountModel)
            .where(LedgerAccountModel.reference.in_(keys))
            # One statement, one deterministic lock order (by reference). Every
            # posting thus locks its accounts in the same sequence, whatever
            # order the caller listed them in, so two postings touching the
            # same accounts queue behind each other instead of deadlocking.
            .order_by(LedgerAccountModel.reference)
            .with_for_update()
        )
        loaded = {}
        for model in models:
            self._loaded[model.reference] = model
            loaded[AccountReference(model.reference)] = account_from_model(model)
        return loaded

    def save(self, account: LedgerAccount) -> None:
        """Write a changed account onto the row THIS unit of work loaded.

        The account must have come back from ``get``/``get_locked`` (or been
        added) through the same unit of work: the write then carries the
        version that unit of work actually saw. With ``get_locked`` the row
        lock serialises the update; without it, that version check is what
        refuses a write based on an out-of-date read.
        """
        model = self._loaded.get(str(account.reference))
        if model is None:
            raise ValueError(
                f"account {account.reference} was not loaded through this unit"
                " of work: load it (get_locked) before saving it"
            )
        model.balance = account.balance.amount
        model.reserved = account.reserved.amount
        model.status = account.status.value

    def journal_balances(self) -> dict[AccountReference, int]:
        totals = self._session.execute(
            select(
                LedgerAccountModel.reference,
                func.coalesce(func.sum(_signed_amount()).cast(BigInteger), 0),
            )
            .outerjoin(
                JournalLineModel,
                JournalLineModel.account_reference == LedgerAccountModel.reference,
            )
            .group_by(LedgerAccountModel.reference)
        )
        return {AccountReference(reference): int(total) for reference, total in totals}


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


class SqlAlchemyPostingOperationRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, operation_id: OperationId) -> PostingOperation | None:
        model = self._session.get(PostingOperationModel, str(operation_id))
        return None if model is None else operation_from_model(model)

    def add(self, operation: PostingOperation) -> None:
        self._session.add(operation_to_model(operation))


class SqlAlchemyReservationRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, reservation: Reservation) -> None:
        self._session.add(reservation_to_model(reservation))

    def get(self, reservation_id: UUID) -> Reservation | None:
        model = self._session.get(ReservationModel, reservation_id)
        return None if model is None else reservation_from_model(model)

    def account_of(self, reservation_id: UUID) -> AccountReference | None:
        # A column, not the row: nothing is cached in the session, so a later
        # ``get`` (after the account is locked) really reads the database.
        reference = self._session.scalar(
            select(ReservationModel.account_reference).where(
                ReservationModel.reservation_id == reservation_id
            )
        )
        return None if reference is None else AccountReference(reference)

    def get_by_operation(self, operation_id: OperationId) -> Reservation | None:
        model = self._session.scalar(
            select(ReservationModel).where(ReservationModel.operation_id == str(operation_id))
        )
        return None if model is None else reservation_from_model(model)

    def save(self, reservation: Reservation) -> None:
        """Write a changed reservation onto its row.

        The row's terms are copied too (unchanged, so no UPDATE for them);
        a database trigger refuses any real rewrite of them.
        """
        model = self._session.get(ReservationModel, reservation.reservation_id)
        if model is None:
            raise ValueError(
                f"reservation {reservation.reservation_id} does not exist; it cannot be saved"
            )
        apply_reservation(model, reservation)

    def due_on(self, account: AccountReference, *, now: datetime) -> tuple[Reservation, ...]:
        active = ReservationModel.status == ReservationStatus.ACTIVE.value
        models = self._session.scalars(
            select(ReservationModel)
            .where(
                ReservationModel.account_reference == str(account),
                active,
                ReservationModel.expires_at <= now,
            )
            .order_by(ReservationModel.reservation_id)
        )
        return tuple(reservation_from_model(model) for model in models)

    def accounts_with_due(self, *, now: datetime) -> tuple[AccountReference, ...]:
        references = self._session.scalars(
            select(ReservationModel.account_reference)
            .where(
                ReservationModel.status == ReservationStatus.ACTIVE.value,
                ReservationModel.expires_at <= now,
            )
            .distinct()
        )
        return tuple(AccountReference(reference) for reference in references)

    def held_amounts(self) -> dict[AccountReference, int]:
        # The SQL mirror of the reserved projection: what the account's
        # ACTIVE reservations hold in total.
        totals = self._session.execute(
            select(
                ReservationModel.account_reference,
                func.coalesce(func.sum(ReservationModel.amount).cast(BigInteger), 0),
            )
            .where(ReservationModel.status == ReservationStatus.ACTIVE.value)
            .group_by(ReservationModel.account_reference)
        )
        return {AccountReference(reference): int(total) for reference, total in totals}

    def record(self, change: ReservationChange) -> None:
        self._session.add(change_to_model(change))
