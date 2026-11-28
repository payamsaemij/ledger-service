"""Reads what finally happened under an operation id — how an unknown outcome is resolved.

A caller whose answer never arrived (the connection dropped, the request
timed out) must not guess whether its posting happened. It asks here, under
the same operation id:

- nothing is recorded under the id (``UnknownOperationError``): nothing was
  posted. A posting records its outcome in the same transaction as the
  posting itself, so no posted entry can exist without its record;
- an outcome is recorded: what finally happened — posted, with the entry it
  posted, or refused and why.

Asking changes nothing. The answer is the recorded one, so it carries
``replayed``: it is not the result of a new attempt. It is worded as a
repeated request would get it, so a caller needs one reading of a result
for both: a posted operation answers ``DUPLICATE`` — it was posted already
— and a refused one its refusal.

An absent record is a fact about now: a request of the caller's that is
still on its way is not recorded yet, and may still post. After an
``UnknownOperationError`` the caller resolves it by sending the request
again, never by assuming it will never arrive.
"""

from app.application.ledger.ports import UnitOfWork
from app.application.ledger.posting import PostingResult, outcome_of
from app.domain.ledger import OperationId, UnknownOperationError


class GetOperationHandler:
    """Reads the outcome recorded under one operation id."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def handle(self, operation_id: OperationId) -> PostingResult:
        with self._uow as uow:
            recorded = uow.operations.get(operation_id)
            uow.rollback()
        if recorded is None:
            raise UnknownOperationError(str(operation_id))
        return outcome_of(recorded, replayed=True)
