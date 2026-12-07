"""Replaying dead letters — the recovery of what the consumer gave up on.

A dead letter is a message the consumer stopped delivering: one it could
never process, or one that kept failing for as long as the delivery policy
waits. It is kept whole, and this use case hands the kept messages back to
the same handler, oldest first:

- the handler takes it now — the cause is fixed, or a newer ledger speaks
  its version: the dead letter is stamped replayed;
- it fails again: the dead letter goes on waiting, with why. Nothing is
  lost and nothing is hurried.

Replaying is safe to repeat. The handler keeps its own guarantees: a
message whose effect landed the first time is recognised by the inbox and
changes nothing twice, so a crash between an effect and its stamp costs one
more replay, never a second effect.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass

from app.application.ledger.events.ports import DeadLetterStore
from app.application.ledger.exceptions import described

logger = logging.getLogger(__name__)

#: At most this many dead letters are replayed per call.
BATCH_LIMIT = 100


@dataclass(frozen=True, slots=True)
class ReplayReport:
    """What one replay came to."""

    #: Handled this time — or found already processed. No longer waiting.
    replayed: int
    #: Failed again; they wait for the next replay.
    still_waiting: int


class ReplayDeadLettersHandler:
    """Hands the dead letters back to their handler, one batch at a time."""

    def __init__(
        self,
        dead_letters: DeadLetterStore,
        handler: Callable[[object], None],
        *,
        batch_limit: int = BATCH_LIMIT,
    ) -> None:
        self._dead_letters = dead_letters
        self._handler = handler
        self._batch_limit = batch_limit

    def replay(self) -> ReplayReport:
        """Replay one batch of the oldest dead letters that still wait."""
        replayed = still_waiting = 0
        for kept in self._dead_letters.pending(self._batch_limit):
            try:
                self._handler(json.loads(kept.value))
            except Exception as error:  # noqa: BLE001 - it goes back to waiting; the rest are replayed
                self._dead_letters.mark_replay_failed(kept.dead_letter_id, described(error))
                logger.warning(
                    "a dead letter could not be replayed; it goes on waiting",
                    extra={"dead_letter_id": str(kept.dead_letter_id), "event_type": kept.event_type},
                    exc_info=error,
                )
                still_waiting += 1
                continue
            self._dead_letters.mark_replayed(kept.dead_letter_id)
            replayed += 1
        return ReplayReport(replayed=replayed, still_waiting=still_waiting)
