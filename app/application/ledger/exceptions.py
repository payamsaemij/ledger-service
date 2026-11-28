"""Errors raised by the use cases themselves, not by a rule of the domain.

The ledger's rules raise the domain's errors (``JournalError`` and its
subclasses). These belong to the application layer: two are raised at the
transaction boundary when another transaction got there first, and one
refuses something only this service issues, a statement cursor.
"""


class OperationAlreadyRecordedError(Exception):
    """Another transaction recorded this operation id first.

    Raised by ``UnitOfWork.commit`` when the operation-id uniqueness
    constraint fires: the caller's transaction has been rolled back in
    full and it must re-read the recorded outcome.
    """


class ConcurrentUpdateError(Exception):
    """Another transaction changed a row this unit of work had loaded.

    Raised by ``UnitOfWork.commit`` or ``flush`` when an optimistic version
    check fails: the row was loaded WITHOUT a lock and someone else wrote
    it first. The transaction has been rolled back in full — retry from a
    fresh unit of work. A posting that locks its accounts (``get_locked``)
    can never hit this.
    """


class InvalidStatementCursorError(ValueError):
    """The cursor is not one this service issued (or not a cursor at all)."""


class ConflictingAccountEventError(Exception):
    """An event contradicts what the ledger already holds.

    A bank account filed under another number, or a number already filed for
    another bank account. The ledger neither guesses nor overwrites: the
    event is left unrecorded, so the consumer reports it and a person sorts
    it out.
    """


class MalformedEventError(ValueError):
    """An inbound message is not a well-formed event envelope.

    Whatever its shape — not a JSON object, a field missing, an unsupported
    ``schema_version``, a value of the wrong kind — it can never be
    processed, so nothing is recorded for it: the consumer reports it after
    its retries instead of keeping it.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"malformed event: {reason}")
