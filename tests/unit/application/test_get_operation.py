"""GetOperationHandler — resolving an outcome the caller never saw (in-memory ports)."""

from uuid import uuid4

import pytest

from app.application.ledger.commands.post_operation import (
    PostOperationCommand,
    PostOperationHandler,
)
from app.application.ledger.commands.reverse_entry import ReverseEntryCommand, ReverseEntryHandler
from app.application.ledger.posting import PostingVerdict
from app.application.ledger.queries.get_operation import GetOperationHandler
from app.domain.ledger import OperationId, TransferPosting, UnknownOperationError
from tests.support.ledger import ALICE, BOB, irr, operation
from tests.unit.application.fakes import InMemoryUnitOfWork, World


def _uow(world: World) -> InMemoryUnitOfWork:
    return InMemoryUnitOfWork(world.store)


def _post(world: World, posting, operation_id: OperationId | None = None):
    return PostOperationHandler(_uow(world)).handle(
        PostOperationCommand(operation_id or operation(), posting)
    )


class TestAnOperationThatWasPosted:
    def test_its_recorded_outcome_is_answered(self, world: World) -> None:
        operation_id = operation()
        posted = _post(world, TransferPosting(ALICE, BOB, irr(1_000), irr(0)), operation_id)

        found = GetOperationHandler(_uow(world)).handle(operation_id)

        # The answer is worded as a retried request would get it: the
        # operation was already posted, and here is the entry it posted.
        assert (found.verdict, found.replayed) == (PostingVerdict.DUPLICATE, True)
        assert found.journal_entry_id == posted.journal_entry_id
        assert found.detail is None

    def test_asking_changes_nothing(self, world: World) -> None:
        operation_id = operation()
        _post(world, TransferPosting(ALICE, BOB, irr(1_000), irr(0)), operation_id)
        recorded = len(world.store.operations)

        for _ in range(2):
            GetOperationHandler(_uow(world)).handle(operation_id)

        assert len(world.store.operations) == recorded
        assert world.posted() == 1
        assert world.store.accounts[BOB].balance == irr(1_000)


class TestAnOperationThatWasRefused:
    def test_the_refusal_and_its_reason_are_answered(self, world: World) -> None:
        operation_id = operation()
        _post(world, TransferPosting(ALICE, BOB, irr(10_000_000), irr(0)), operation_id)

        found = GetOperationHandler(_uow(world)).handle(operation_id)

        assert (found.verdict, found.replayed) == (PostingVerdict.INSUFFICIENT_FUNDS, True)
        assert found.journal_entry_id is None
        assert found.detail  # why the ledger refused it


class TestAnOperationNobodyAskedFor:
    def test_nothing_recorded_under_the_id_is_proof_that_nothing_was_posted(self, world: World) -> None:
        operation_id = OperationId(f"{uuid4()}:execute")

        with pytest.raises(UnknownOperationError, match="is unknown: nothing was posted under it"):
            GetOperationHandler(_uow(world)).handle(operation_id)

        assert operation_id not in world.store.operations  # asking is not asking to record


class TestACorrection:
    def test_the_outcome_of_a_reversal_is_answered_like_any_other_operation(self, world: World) -> None:
        posted = _post(world, TransferPosting(ALICE, BOB, irr(1_000), irr(25)))
        reversal_id = OperationId(f"{uuid4()}:reverse")
        reversed_ = ReverseEntryHandler(_uow(world)).handle(
            ReverseEntryCommand(
                reversal_id,
                posted.operation_id,
                reason="sent twice",
                requested_by="transfer-service",
            )
        )

        found = GetOperationHandler(_uow(world)).handle(reversal_id)

        assert (found.verdict, found.journal_entry_id) == (
            PostingVerdict.DUPLICATE,
            reversed_.journal_entry_id,
        )
        # The operation that was reversed answers as posted still: the
        # status says what was posted under an id, not whether it stands.
        original = GetOperationHandler(_uow(world)).handle(posted.operation_id)
        assert (original.verdict, original.journal_entry_id) == (
            PostingVerdict.DUPLICATE,
            posted.journal_entry_id,
        )
