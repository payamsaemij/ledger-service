"""The ledger account repository."""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import BigInteger, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.domain.ledger.accounts.account import LedgerAccount
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.infrastructure.db.mappers.account import (
    account_from_model,
    account_to_model,
    account_values,
)
from app.infrastructure.db.models.account import LedgerAccountModel
from app.infrastructure.db.models.journal import JournalLineModel
from app.infrastructure.db.repositories.sql import _signed_amount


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

    def add_if_absent(self, account: LedgerAccount) -> bool:
        """Store ``account`` unless one with its reference is stored already.

        One statement decides and inserts, so two units of work provisioning
        the same account cannot both create it — and neither of them fails:
        the second simply finds nothing to do. The account that is there
        already is neither read nor locked, let alone changed.
        """
        inserted = self._session.scalars(
            insert(LedgerAccountModel)
            .values(**account_values(account))
            .on_conflict_do_nothing(index_elements=[LedgerAccountModel.reference])
            .returning(LedgerAccountModel.reference)
        ).one_or_none()
        return inserted is not None

    def get(self, reference: AccountReference) -> LedgerAccount | None:
        model = self._session.get(LedgerAccountModel, str(reference))
        if model is None:
            return None
        self._loaded[model.reference] = model
        return account_from_model(model)

    def reference_of_bank_account(self, bank_account_id: UUID) -> AccountReference | None:
        # Only the reference is read: the account's row stays unloaded, so
        # a later ``get_locked`` in this unit of work really loads it.
        reference = self._session.scalar(
            select(LedgerAccountModel.reference).where(
                LedgerAccountModel.bank_account_id == bank_account_id
            )
        )
        return None if reference is None else AccountReference(reference)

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
        model.status_changed_at = account.status_changed_at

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
