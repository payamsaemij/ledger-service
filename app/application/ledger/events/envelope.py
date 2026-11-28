"""The wire envelope every event on the platform's topics is wrapped in (CONTRACT-C).

``{event_id, event_type, aggregate_id, occurred_at, producer, schema_version,
payload}`` as JSON over UTF-8, keyed on the topic by the aggregate id.
Delivery is at-least-once, so ``event_id`` is what a consumer dedupes on:
producers mint it when they record the event, never when they publish it.

Parsing is strict on purpose. A message that is not a well-formed envelope
is refused before anything looks at what it says: an event the ledger
cannot identify (no ``event_id`` to dedupe on) or place in time (no
``occurred_at`` to order by) must not have an effect.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.application.ledger.exceptions import MalformedEventError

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


def parse_event(message: object) -> Event:
    """The event a message carries; ``MalformedEventError`` when it carries none."""
    if not isinstance(message, Mapping):
        raise MalformedEventError("the message is not a JSON object")
    missing = [field for field in FIELDS if field not in message]
    if missing:
        raise MalformedEventError(f"missing field(s): {', '.join(missing)}")
    if message["schema_version"] != SCHEMA_VERSION:
        raise MalformedEventError(
            f"unsupported schema_version {message['schema_version']!r}"
            f" (expected {SCHEMA_VERSION})"
        )
    if not isinstance(message["payload"], Mapping):
        raise MalformedEventError("payload is not a JSON object")
    return Event(
        event_id=_uuid(message, "event_id"),
        event_type=_text(message, "event_type"),
        aggregate_id=_uuid(message, "aggregate_id"),
        occurred_at=_moment(message["occurred_at"]),
        producer=_text(message, "producer"),
        payload=message["payload"],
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
) -> dict[str, Any]:
    """Wrap what the ledger announces in the same envelope."""
    return {
        "event_id": str(event_id),
        "event_type": event_type,
        "aggregate_id": str(aggregate_id),
        "occurred_at": _iso_utc(occurred_at),
        "producer": producer,
        "schema_version": SCHEMA_VERSION,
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
