"""The posting-operation repository."""

from sqlalchemy.orm import Session

from app.domain.ledger.journal.posting_operation import PostingOperation
from app.domain.ledger.value_objects.operation_id import OperationId
from app.infrastructure.db.mappers.posting_operation import (
    operation_from_model,
    operation_to_model,
)
from app.infrastructure.db.models.posting_operation import PostingOperationModel


class SqlAlchemyPostingOperationRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, operation_id: OperationId) -> PostingOperation | None:
        model = self._session.get(PostingOperationModel, str(operation_id))
        return None if model is None else operation_from_model(model)

    def add(self, operation: PostingOperation) -> None:
        self._session.add(operation_to_model(operation))
