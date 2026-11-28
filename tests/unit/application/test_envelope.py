"""The wire envelope: what the ledger accepts as an event, and what it sends."""

from uuid import uuid4

import pytest

from app.application.ledger.events.envelope import FIELDS, build_envelope, parse_event
from app.application.ledger.exceptions import MalformedEventError
from tests.support.events import account_status_changed, at

BANK_ACCOUNT = uuid4()


def _a_status_event() -> dict:
    return account_status_changed(BANK_ACCOUNT, "ACTIVE", previous_status="PENDING_ACTIVATION", occurred_at=at(1))


def test_an_envelope_is_taken_apart_into_an_event() -> None:
    message = _a_status_event()

    event = parse_event(message)

    assert str(event.event_id) == message["event_id"]
    assert (event.event_type, event.aggregate_id) == ("account.status.changed", BANK_ACCOUNT)
    assert event.occurred_at == at(1)
    assert event.occurred_at.utcoffset() is not None
    assert (event.producer, dict(event.payload)) == (
        "account-service",
        {"account_id": str(BANK_ACCOUNT), "previous_status": "PENDING_ACTIVATION", "new_status": "ACTIVE"},
    )


@pytest.mark.parametrize("field", FIELDS)
def test_an_envelope_missing_a_field_is_not_an_event(field: str) -> None:
    message = _a_status_event()
    del message[field]

    with pytest.raises(MalformedEventError, match=field):
        parse_event(message)


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (b"not json", "not a JSON object"),
        ([], "not a JSON object"),
        ("text", "not a JSON object"),
    ],
)
def test_only_a_json_object_can_be_an_event(message, reason: str) -> None:
    with pytest.raises(MalformedEventError, match=reason):
        parse_event(message)


@pytest.mark.parametrize("version", [2, 0, "1", None])
def test_another_schema_version_is_not_understood(version) -> None:
    message = {**_a_status_event(), "schema_version": version}

    with pytest.raises(MalformedEventError, match="unsupported schema_version"):
        parse_event(message)


@pytest.mark.parametrize("field", ["event_id", "aggregate_id"])
@pytest.mark.parametrize("value", ["not a uuid", 42, None])
def test_the_ids_must_be_uuids(field: str, value) -> None:
    with pytest.raises(MalformedEventError, match=field):
        parse_event({**_a_status_event(), field: value})


@pytest.mark.parametrize("value", ["", "   ", 7, None])
@pytest.mark.parametrize("field", ["event_type", "producer"])
def test_the_type_and_the_producer_must_be_named(field: str, value) -> None:
    with pytest.raises(MalformedEventError, match=field):
        parse_event({**_a_status_event(), field: value})


@pytest.mark.parametrize("payload", ["a string", 12, [], None])
def test_the_payload_must_be_an_object(payload) -> None:
    with pytest.raises(MalformedEventError, match="payload is not a JSON object"):
        parse_event({**_a_status_event(), "payload": payload})


@pytest.mark.parametrize("value", ["2026-01-01T12:00:05", "2026-01-01 12:00:05", "not a date", 12345, None])
def test_the_moment_must_say_which_time_zone_it_is_in(value) -> None:
    """Without a time zone there is no instant to order a stale event by."""
    with pytest.raises(MalformedEventError, match="occurred_at"):
        parse_event({**_a_status_event(), "occurred_at": value})


@pytest.mark.parametrize(
    "value",
    ["2026-01-01T12:00:05Z", "2026-01-01T12:00:05+00:00", "2026-01-01T15:30:05+03:30"],
)
def test_the_moment_is_read_in_whatever_zone_it_was_written_in(value: str) -> None:
    event = parse_event({**_a_status_event(), "occurred_at": value})

    assert event.occurred_at == at(5)


def test_what_the_ledger_sends_is_the_same_envelope() -> None:
    event_id, aggregate_id = uuid4(), uuid4()

    sent = build_envelope(
        event_id=event_id,
        event_type="ledger.account.provisioned",
        aggregate_id=aggregate_id,
        occurred_at=at(1),
        payload={"account_number": "901019700101123456"},
        producer="ledger-service",
    )

    assert set(sent) == set(FIELDS)
    assert sent["occurred_at"] == "2026-01-01T12:00:01Z"
    assert (sent["schema_version"], sent["producer"]) == (1, "ledger-service")
    # Round trip: the ledger's own envelope parses by the same strict rule.
    parsed = parse_event(sent)
    assert (parsed.event_id, parsed.aggregate_id) == (event_id, aggregate_id)
