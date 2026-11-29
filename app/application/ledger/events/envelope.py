"""The wire envelope every event on the platform's topics is wrapped in (CONTRACT-C).

``{event_id, event_type, aggregate_id, occurred_at, producer, schema_version,
payload}`` as JSON over UTF-8, keyed on the topic by the aggregate id.
Delivery is at-least-once, so ``event_id`` is what a consumer dedupes on:
producers mint it when they record the event, never when they publish it.

``schema_version`` is the version of the event's contract — the envelope and
the payload of its type. Parsing is strict on everything a consumer must be
able to rely on, and says what version an event is without judging it:
which versions the ledger speaks is the handler's business (see
``account_events`` and ``ledger_events``).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.application.ledger.exceptions import MalformedEventError

#: The version of everything the ledger publishes today.
SCHEMA_VERSION = 1

#: What every envelope carries, whatever its type.
FIELDS = (
    "event_id",
    "event_type",
    "aggregate_id",
    "occurred_at",
    "producer",
    "schema_version",
    "payload",
)

#: How much of an event type the ledger keeps; the rest is in the message.
EVENT_TYPE_MAX_LENGTH = 64


@dataclass(frozen=True, slots=True)
class Event:
    """One inbound event, taken out of its envelope."""

    event_id: UUID
    event_type: str
    aggregate_id: UUID
    #: The moment the event happened at its producer.
    occurred_at: datetime
    producer: str
    payload: Mapping[str, object]
    #: The version of the event's contract, as its producer numbered it.
    schema_version: int


def parse_event(message: object) -> Event:
    """The event a message carries; ``MalformedEventError`` when it carries none."""
    if not isinstance(message, Mapping):
        raise MalformedEventError("the message is not a JSON object")
    missing = [field for field in FIELDS if field not in message]
    if missing:
        raise MalformedEventError(f"missing field(s): {', '.join(missing)}")
    if not isinstance(message["payload"], Mapping):
        raise MalformedEventError("payload is not a JSON object")
    return Event(
        event_id=_uuid(message, "event_id"),
        event_type=_text(message, "event_type"),
        aggregate_id=_uuid(message, "aggregate_id"),
        occurred_at=_moment(message["occurred_at"]),
        producer=_text(message, "producer"),
        payload=message["payload"],
        schema_version=_version(message["schema_version"]),
    )


@dataclass(frozen=True, slots=True)
class EventIdentity:
    """What a message says it is — believed only as far as its shape goes.

    This is what is kept of a message the ledger could not process. Its
    ``event_id`` (when it is a uuid) recognises the message if it is ever
    delivered again, and its type and version say what it claimed to be.
    """

    event_id: UUID | None
    event_type: str | None
    schema_version: int | None


def identify(message: object) -> EventIdentity:
    """The identity of a message that may not be an event at all.

    Never raises: a message that is not a JSON object, or names things it
    cannot, is simply a message with nothing to go by.
    """
    if not isinstance(message, Mapping):
        return EventIdentity(None, None, None)
    try:
        event_id: UUID | None = UUID(str(message["event_id"]))
    except (KeyError, TypeError, ValueError):
        event_id = None
    claimed = message.get("event_type")
    # No more of a type than the ledger keeps: the message itself has the rest.
    event_type = claimed[:EVENT_TYPE_MAX_LENGTH] if isinstance(claimed, str) else None
    version = message.get("schema_version")
    return EventIdentity(
        event_id,
        event_type,
        version if isinstance(version, int) and not isinstance(version, bool) else None,
    )


def uuid_field(payload: Mapping[str, object], key: str) -> UUID:
    """A payload field that must be a UUID; it names something the ledger looks up."""
    if key not in payload:
        raise MalformedEventError(f"payload is missing the {key!r} field")
    try:
        return UUID(str(payload[key]))
    except (TypeError, ValueError) as error:
        raise MalformedEventError(f"payload field {key!r} is not a uuid: {payload[key]!r}") from error


def text_field(payload: Mapping[str, object], key: str) -> str:
    """A payload field that must be a non-empty string."""
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise MalformedEventError(f"payload field {key!r} is not a non-empty string")
    return value


def build_envelope(
    *,
    event_id: UUID,
    event_type: str,
    aggregate_id: UUID,
    occurred_at: datetime,
    payload: Mapping[str, object],
    producer: str,
    schema_version: int = SCHEMA_VERSION,
) -> dict[str, Any]:
    """Wrap what the ledger announces in the same envelope."""
    return {
        "event_id": str(event_id),
        "event_type": event_type,
        "aggregate_id": str(aggregate_id),
        "occurred_at": _iso_utc(occurred_at),
        "producer": producer,
        "schema_version": schema_version,
        "payload": dict(payload),
    }


def _uuid(message: Mapping[str, object], key: str) -> UUID:
    try:
        return UUID(str(message[key]))
    except (TypeError, ValueError) as error:
        raise MalformedEventError(f"field {key!r} is not a uuid: {message[key]!r}") from error


def _text(message: Mapping[str, object], key: str) -> str:
    value = message[key]
    if not isinstance(value, str) or not value.strip():
        raise MalformedEventError(f"field {key!r} is not a non-empty string")
    return value


def _version(value: object) -> int:
    """A version is a positive whole number; anything else is not an event."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise MalformedEventError(f"schema_version is not a positive whole number: {value!r}")
    return value


def _moment(value: object) -> datetime:
    """An ISO-8601 instant that says which time zone it is in."""
    if not isinstance(value, str):
        raise MalformedEventError(f"occurred_at is not a string: {value!r}")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as error:
        raise MalformedEventError(f"occurred_at is not an ISO-8601 instant: {value!r}") from error
    if moment.utcoffset() is None:
        # Without a time zone there is no instant to order events by.
        raise MalformedEventError(f"occurred_at carries no time zone: {value!r}")
    return moment


def _iso_utc(moment: datetime) -> str:
    """Canonical ISO-8601 UTC string (``...Z``)."""
    if moment.utcoffset() is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")
