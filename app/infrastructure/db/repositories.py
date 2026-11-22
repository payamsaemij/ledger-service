"""SQLAlchemy implementations of the ledger repositories.

Each repository is bound to ONE session — the one its unit of work opened —
so everything it stages joins that unit of work's transaction. Nothing here
decides when to commit: that is the unit of work's job.
"""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import select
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
from app.infrastructure.db.models.journal import JournalEntryModel
from app.infrastructure.db.models.posting_operation import PostingOperationModel


class SqlAlchemyLedgerAccountRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, account: LedgerAccount) -> None:
        self._session.add(account_to_model(account))

    def get(self, reference: AccountReference) -> LedgerAccount | None:
        model = self._session.get(LedgerAccountModel, str(reference))
        return None if model is None else account_from_model(model)

    def get_locked(
        self, references: Collection[AccountReference]
    ) -> dict[AccountReference, LedgerAccount]:
        keys = [str(reference) for reference in references]
        if not keys:
            return {}
        models = self._session.scalars(
            select(LedgerAccountModel)
            .where(LedgerAccountModel.reference.in_(keys))
            # One statement, one deterministic lock order (by reference): two
            # postings touching the same accounts in opposite directions lock
            # them in the same sequence, so they queue instead of deadlocking.
            .order_by(LedgerAccountModel.reference)
            .with_for_update()
        )
        return {AccountReference(model.reference): account_from_model(model) for model in models}

    def save(self, account: LedgerAccount) -> None:
        """Write a changed account onto its row.

        The row must already exist (accounts are created through ``add``).
        When this unit of work loaded it through ``get_locked`` the row lock
        serialises the update; otherwise the optimistic ``version`` column
        still refuses a write based on a state another transaction has
        since changed (StaleDataError at flush).
        """
        model = self._session.get(LedgerAccountModel, str(account.reference))
        if model is None:
            raise ValueError(
                f"account {account.reference} is not provisioned; it cannot be saved"
            )
        model.balance = account.balance.amount
        model.status = account.status.value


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
