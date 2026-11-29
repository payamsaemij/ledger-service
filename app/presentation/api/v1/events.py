"""The event-delivery API: what was given up on, and the way back.

Internal service API: every endpoint here is for services that hold
``events:manage`` — an operator's scope, handed to few (see
``app.presentation.deps.require``).

Two things can stop an event at the ledger's boundary. An event the ledger
recorded that the broker will never take is ABANDONED, and a message the
consumer gave up on is a DEAD LETTER; both are kept whole, with why, until
an operator sends them back. Both ways back are safe to repeat: the inbox
keeps a replayed event from having an effect twice, and a republished event
carries the ``event_id`` it was minted with.

What waits is also counted by ``GET /reconciliation`` and exported to the
metrics; these endpoints are to look at it one message at a time.
"""

from fastapi import APIRouter, Depends, Query

from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.events.outbox_publisher import OutboxPublisher
from app.application.ledger.events.replay_dead_letters import ReplayDeadLettersHandler
from app.infrastructure.config import Settings
from app.infrastructure.db.repositories.dead_letter_event import SqlAlchemyDeadLetterStore
from app.infrastructure.db.repositories.outbox_event import SqlAlchemyEventOutbox
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.infrastructure.events import LEDGER_EVENTS_TOPIC
from app.infrastructure.events.broker import KafkaEventBroker
from app.presentation.deps import (
    ACCESS_REFUSALS,
    Scope,
    get_session_factory,
    get_settings,
    require,
)
from app.presentation.schemas.events import (
    AbandonedEventRead,
    DeadLetterRead,
    ReplayRead,
    RequeueRead,
    to_abandoned_event_read,
    to_dead_letter_read,
)

router = APIRouter(
    prefix="/events",
    tags=["events"],
    responses=ACCESS_REFUSALS,
    dependencies=[Depends(require(Scope.EVENTS_MANAGE))],
)


@router.get("/dead-letters", response_model=list[DeadLetterRead])
def list_dead_letters(
    limit: int = Query(default=50, ge=1, le=200, description="Dead letters to return."),
    session_factory=Depends(get_session_factory),
) -> list[DeadLetterRead]:
    """The dead letters that still wait for a replay, oldest first."""
    kept = SqlAlchemyDeadLetterStore(session_factory).pending(limit)
    return [to_dead_letter_read(dead_letter) for dead_letter in kept]


@router.post("/dead-letters/replay", response_model=ReplayRead)
def replay_dead_letters(session_factory=Depends(get_session_factory)) -> ReplayRead:
    """Hand every waiting dead letter back to its handler.

    One that is taken stops waiting; one that fails again goes on waiting,
    with why. Nothing is applied twice.
    """
    store = SqlAlchemyDeadLetterStore(session_factory)
    handler = AccountLifecycleHandler(lambda: SqlAlchemyUnitOfWork(session_factory))
    report = ReplayDeadLettersHandler(store, handler.handle).replay()
    return ReplayRead(replayed=report.replayed, still_waiting=report.still_waiting)


@router.get("/abandoned", response_model=list[AbandonedEventRead])
def list_abandoned(session_factory=Depends(get_session_factory)) -> list[AbandonedEventRead]:
    """The events the publisher set aside, oldest first."""
    return [
        to_abandoned_event_read(event)
        for event in SqlAlchemyEventOutbox(session_factory).abandoned()
    ]


@router.post("/abandoned/requeue", response_model=RequeueRead)
def requeue_abandoned(
    settings: Settings = Depends(get_settings),
    session_factory=Depends(get_session_factory),
) -> RequeueRead:
    """Put every abandoned event back to waiting; the publisher takes them on its next cycle."""
    broker = KafkaEventBroker(settings.kafka_bootstrap_servers)
    publisher = OutboxPublisher(
        outbox=SqlAlchemyEventOutbox(session_factory), broker=broker, topic=LEDGER_EVENTS_TOPIC
    )
    try:
        requeued = publisher.requeue_abandoned()
    finally:
        broker.close()
    return RequeueRead(requeued=requeued)
