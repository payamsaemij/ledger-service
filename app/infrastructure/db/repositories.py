"""SQLAlchemy implementations of the ledger repositories.

Each repository is bound to ONE session — the one its unit of work opened —
so everything it stages joins that unit of work's transaction. Nothing here
decides when to commit: that is the unit of work's job.
"""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import BigInteger, case, func, select
from sqlalchemy.orm import Session

from app.domain.ledger.account import LedgerAccount
from app.domain.ledger.account_reference import AccountReference
from app.domain.ledger.journal import JournalEntry
from app.domain.ledger.operation_id import OperationId
from app.domain.ledger.posting_operation import PostingOperation
from app.infrastructure.db.mappers import (
    account_from_model,
    account_to_model,
    entry_from_model,
    entry_to_model,
    operation_from_model,
    operation_to_model,
)
from app.infrastructure.db.models.account import LedgerAccountModel
from app.infrastructure.db.models.journal import JournalEntryModel, JournalLineModel
from app.infrastructure.db.models.posting_operation import PostingOperationModel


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
        model.status = account.status.value

    def journal_balances(self) -> dict[AccountReference, int]:
        # The SQL mirror of the domain's net_movement: a line on the account's
        # normal side adds its amount, a line on the other side subtracts it.
        signed_amount = case(
            (
                JournalLineModel.direction == LedgerAccountModel.normal_balance,
                JournalLineModel.amount,
            ),
            else_=-JournalLineModel.amount,
        )
        totals = self._session.execute(
            select(
                LedgerAccountModel.reference,
                func.coalesce(func.sum(signed_amount).cast(BigInteger), 0),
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


class SqlAlchemyPostingOperationRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, operation_id: OperationId) -> PostingOperation | None:
        model = self._session.get(PostingOperationModel, str(operation_id))
        return None if model is None else operation_from_model(model)

    def add(self, operation: PostingOperation) -> None:
        self._session.add(operation_to_model(operation))
