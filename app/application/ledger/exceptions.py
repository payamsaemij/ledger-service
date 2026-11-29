"""Errors raised by the use cases themselves, not by a rule of the domain.

The ledger's rules raise the domain's errors (``JournalError`` and its
subclasses). These belong to the application layer: two are raised at the
transaction boundary when another transaction got there first, one refuses
something only this service issues, a statement cursor, and the rest say
what became of an event that could not cross the ledger's boundary.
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


class UnprocessableEventError(Exception):
    """An inbound event the ledger can never apply as it is.

    Delivering it again cannot help, so the consumer does not retry it: the
    message is dead-lettered at once and kept until it is replayed — once
    the cause is fixed, or a later version of the ledger speaks its
    version. Anything else a handler raises is a passing failure (the
    database is down, say) and is retried. This is the base of every such
    refusal.
    """


class MalformedEventError(UnprocessableEventError):
    """An inbound message is not a well-formed event envelope.

    Whatever its shape — not a JSON object, a field missing, a value of the
    wrong kind — it can never be processed, so nothing is recorded for it.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"malformed event: {reason}")


class UnsupportedEventVersionError(UnprocessableEventError):
    """An event of a type the ledger follows, in a version it does not speak.

    A producer is never upgraded at the same instant as its consumers, so a
    newer Account Service can send a new version before the ledger learned
    it. Nothing is guessed at: the event waits among the dead letters until
    a ledger that speaks the version replays it.
    """

    def __init__(self, event_type: str, version: int, supported: list[int]) -> None:
        super().__init__(
            f"{event_type} with schema_version {version} is not a version the ledger"
            f" speaks (it speaks {', '.join(str(number) for number in supported)})"
        )


class ConflictingAccountEventError(UnprocessableEventError):
    """An event contradicts what the ledger already holds.

    A bank account filed under another number, or a number already filed for
    another bank account. The ledger neither guesses nor overwrites: the
    event is left unrecorded, so it is dead-lettered and a person sorts it
    out.
    """


class EventUnpublishableError(Exception):
    """An event the ledger recorded cannot be published as it is, ever.

    The broker refused the record itself, or its envelope cannot be built:
    publishing it again would fail the same way. The publisher abandons the
    row — it stays in the outbox, with the reason, until an operator
    re-queues it. A broker that is merely away raises anything else: such a
    row is retried for as long as it takes.
    """


def described(error: BaseException) -> str:
    """An error as a record keeps it: its kind, and what it said."""
    return f"{type(error).__name__}: {error}"
