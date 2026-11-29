"""The wire envelope: what the ledger accepts as an event, and what it sends."""

from uuid import UUID, uuid4

import pytest

from app.application.ledger.events.envelope import (
    EVENT_TYPE_MAX_LENGTH,
    FIELDS,
    EventIdentity,
    build_envelope,
    identify,
    parse_event,
)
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
    assert event.schema_version == 1  # read, not judged: which versions the ledger speaks is the handler's business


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


def test_the_version_is_read_without_being_judged() -> None:
    """A newer producer's event is not malformed; it is for the handler to speak or refuse."""
    event = parse_event({**_a_status_event(), "schema_version": 2})

    assert event.schema_version == 2


@pytest.mark.parametrize("version", [0, -1, "1", 1.0, True, None])
def test_a_version_that_is_not_a_positive_whole_number_is_not_an_event(version) -> None:
    with pytest.raises(MalformedEventError, match="schema_version"):
        parse_event({**_a_status_event(), "schema_version": version})


class TestWhatAMessageSaysItIs:
    """``identify`` is for the record kept of a message the ledger could not process."""

    def test_an_event_is_identified_by_its_id_its_type_and_its_version(self) -> None:
        message = {**_a_status_event(), "schema_version": 3}

        assert identify(message) == EventIdentity(
            UUID(message["event_id"]), "account.status.changed", 3
        )

    @pytest.mark.parametrize(
        "message",
        [b"not json", [], "text", None, {}, {"event_id": "not a uuid", "schema_version": "1"}],
    )
    def test_a_message_that_says_nothing_usable_is_identified_by_nothing(self, message) -> None:
        assert identify(message) == EventIdentity(None, None, None)

    def test_whatever_is_usable_is_believed_and_no_more(self) -> None:
        message = {"event_id": "not a uuid", "event_type": "a" * 100, "schema_version": True}

        identity = identify(message)

        assert identity == EventIdentity(None, "a" * EVENT_TYPE_MAX_LENGTH, None)
        assert identity.event_type == "a" * 64  # no more of a type than the ledger keeps

    def test_a_partly_readable_message_keeps_what_it_has(self) -> None:
        message = {"event_id": str(uuid4()), "event_type": 7, "schema_version": 2}

        assert identify(message) == EventIdentity(UUID(message["event_id"]), None, 2)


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
    assert (parsed.event_id, parsed.aggregate_id, parsed.schema_version) == (event_id, aggregate_id, 1)


def test_the_version_declared_for_an_event_is_the_one_it_leaves_in() -> None:
    sent = build_envelope(
        event_id=uuid4(),
        event_type="ledger.account.provisioned",
        aggregate_id=uuid4(),
        occurred_at=at(1),
        payload={},
        producer="ledger-service",
        schema_version=2,
    )

    assert sent["schema_version"] == 2
