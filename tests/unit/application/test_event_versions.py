"""Event versions — what the ledger speaks on both sides of its boundary.

A producer is never upgraded at the same instant as its consumers, so for a
while two versions of one event are on a topic. These tests pin how the
ledger lives with that: it applies every version it speaks and refuses the
ones it does not, and it publishes each of its own events under a declared
version, with a payload that does not change under it.

No second version of an Account Service event exists yet: version 2 in
these tests is one the tests made up (``tests.support.versions``).
"""

from uuid import UUID, uuid4

import pytest

from app.application.ledger.events.account_events import (
    ACCOUNT_OPENED,
    ACCOUNT_STATUS_CHANGED,
    HANDLER_NAME,
    AccountLifecycleHandler,
)
from app.application.ledger.events.envelope import SCHEMA_VERSION, parse_event
from app.application.ledger.events.ledger_events import (
    ACCOUNT_CLOSING,
    ACCOUNT_PROVISIONED,
    ACCOUNT_PROVISIONING_FAILED,
    PUBLISHED_VERSIONS,
    envelope_of,
    record_account_closing,
    record_account_provisioned,
    record_provisioning_failed,
)
from app.application.ledger.events.ports import PendingOutboxEvent
from app.application.ledger.exceptions import (
    EventUnpublishableError,
    UnprocessableEventError,
    UnsupportedEventVersionError,
)
from app.domain.ledger import AccountReference, LedgerAccount, LedgerAccountStatus, default_chart
from tests.support.events import (
    ALICES_NUMBER,
    CAROLS_NUMBER,
    account_opened,
    account_status_changed,
    at,
    deliver,
)
from tests.support.versions import (
    ALedgerThatSpeaksVersion2,
    opening_v2,
    status_changed_v2,
)
from tests.unit.application.fakes import InMemoryStore, InMemoryUnitOfWork


def _ledger(handler_type=AccountLifecycleHandler) -> tuple[InMemoryStore, AccountLifecycleHandler]:
    store = InMemoryStore()
    return store, handler_type(lambda: InMemoryUnitOfWork(store))


class TestWhatTheLedgerSpeaks:
    def test_the_versions_it_speaks_are_one_table(self) -> None:
        assert set(AccountLifecycleHandler.SUPPORTED) == {
            (ACCOUNT_OPENED, SCHEMA_VERSION),
            (ACCOUNT_STATUS_CHANGED, SCHEMA_VERSION),
        }
        assert set(ALedgerThatSpeaksVersion2.SUPPORTED) == {
            (ACCOUNT_OPENED, 1),
            (ACCOUNT_STATUS_CHANGED, 1),
            (ACCOUNT_OPENED, 2),
            (ACCOUNT_STATUS_CHANGED, 2),
        }

    def test_an_opening_is_applied_in_both_versions_the_ledger_speaks(self) -> None:
        store, handler = _ledger(ALedgerThatSpeaksVersion2)
        first, second = uuid4(), uuid4()

        deliver(handler, account_opened(first, ALICES_NUMBER, occurred_at=at(0)))
        deliver(handler, opening_v2(second, CAROLS_NUMBER, occurred_at=at(0)))

        opened = [(account.bank_account_id, str(account.reference)) for account in store.accounts.values()]
        assert opened == [(first, ALICES_NUMBER), (second, CAROLS_NUMBER)]

    def test_a_status_change_is_applied_in_both_versions(self) -> None:
        store, handler = _ledger(ALedgerThatSpeaksVersion2)
        bank_account = uuid4()
        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))

        deliver(handler, status_changed_v2(bank_account, "FROZEN", occurred_at=at(30)))

        account = store.accounts[AccountReference(ALICES_NUMBER)]
        assert (account.status, account.status_changed_at) == (LedgerAccountStatus.FROZEN, at(30))

    def test_a_version_it_does_not_speak_is_refused_as_it_is_and_left_unrecorded(self) -> None:
        store, handler = _ledger()
        newer = opening_v2(uuid4(), ALICES_NUMBER, occurred_at=at(0))

        with pytest.raises(
            UnsupportedEventVersionError,
            match=r"account\.opened with schema_version 2 is not a version the ledger speaks \(it speaks 1\)",
        ) as refused:
            deliver(handler, newer)

        assert isinstance(refused.value, UnprocessableEventError)  # what the consumer dead-letters at once
        assert (store.accounts, store.outbox, store.deferred, store.processed) == ({}, [], {}, {})

    def test_an_event_of_a_type_the_ledger_does_not_act_on_is_ignored_whatever_its_version(
        self,
    ) -> None:
        store, handler = _ledger()
        message = account_status_changed(uuid4(), "ACTIVE", previous_status=None, occurred_at=at(0))
        message["event_type"] = "account.holders.changed"
        message["schema_version"] = 7

        deliver(handler, message)

        assert (store.accounts, store.outbox, store.deferred) == ({}, [], {})
        assert store.processed[UUID(message["event_id"])] == (
            HANDLER_NAME,
            "ignored event_type 'account.holders.changed'",
        )

    def test_a_status_change_that_waits_for_its_account_is_kept_in_the_terms_it_is_applied_in(
        self,
    ) -> None:
        """Whatever version said it, what waits says ``account_id`` and ``new_status``."""
        store, handler = _ledger(ALedgerThatSpeaksVersion2)
        bank_account = uuid4()

        deliver(handler, status_changed_v2(bank_account, "FROZEN", occurred_at=at(30)))

        (waiting,) = [holder.event for holder in store.deferred.values()]
        assert dict(waiting.payload) == {"account_id": str(bank_account), "new_status": "FROZEN"}

        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))

        account = store.accounts[AccountReference(ALICES_NUMBER)]
        assert (account.status, account.status_changed_at) == (LedgerAccountStatus.FROZEN, at(30))


class Recorder:
    """The outbox as the ledger's own events see it."""

    def __init__(self) -> None:
        self.recorded: list[tuple[str, UUID, dict]] = []

    def record(self, event_type: str, aggregate_id: UUID, payload: dict) -> None:
        self.recorded.append((event_type, aggregate_id, dict(payload)))


def _an_account(bank_account: UUID) -> LedgerAccount:
    return LedgerAccount.provision(
        AccountReference(ALICES_NUMBER), default_chart(), bank_account_id=bank_account
    )


def _everything_the_ledger_announces_about(bank_account: UUID) -> Recorder:
    recorder = Recorder()
    record_account_provisioned(recorder, _an_account(bank_account))
    record_provisioning_failed(
        recorder, bank_account_id=bank_account, account_number="not a number!", reason="why"
    )
    record_account_closing(recorder, _an_account(bank_account))
    return recorder


class TestWhatTheLedgerAnnounces:
    def test_every_event_the_ledger_records_leaves_under_a_declared_version(self) -> None:
        recorder = _everything_the_ledger_announces_about(uuid4())

        assert {event_type for event_type, _, _ in recorder.recorded} == set(PUBLISHED_VERSIONS)
        assert set(PUBLISHED_VERSIONS.values()) == {SCHEMA_VERSION}

    @pytest.mark.parametrize(
        ("event_type", "fields"),
        [
            (ACCOUNT_PROVISIONED, {"account_id", "account_number", "control_code"}),
            (ACCOUNT_PROVISIONING_FAILED, {"account_id", "account_number", "reason"}),
            (ACCOUNT_CLOSING, {"account_id", "account_number", "balance", "currency"}),
        ],
    )
    def test_what_an_event_says_is_the_contract_it_is_published_under(self, event_type, fields) -> None:
        """A consumer learned this exact shape under version 1: it does not change there."""
        bank_account = uuid4()

        recorder = _everything_the_ledger_announces_about(bank_account)

        (recorded_type, aggregate_id, payload), = [
            row for row in recorder.recorded if row[0] == event_type
        ]
        assert aggregate_id == bank_account  # the topic key: one account, one order
        assert set(payload) == fields

    def test_the_envelope_says_which_version_an_event_is(self) -> None:
        for event_type, version in PUBLISHED_VERSIONS.items():
            row = PendingOutboxEvent(
                event_id=uuid4(),
                event_type=event_type,
                aggregate_id=uuid4(),
                payload={},
                created_at=at(1),
                publish_attempts=0,
            )

            event = parse_event(envelope_of(row))

            assert (event.event_type, event.schema_version, event.event_id) == (
                event_type,
                version,
                row.event_id,
            )

    def test_an_event_no_version_is_declared_for_cannot_be_published(self) -> None:
        row = PendingOutboxEvent(
            event_id=uuid4(),
            event_type="ledger.something.new",
            aggregate_id=uuid4(),
            payload={},
            created_at=at(1),
            publish_attempts=0,
        )

        with pytest.raises(
            EventUnpublishableError,
            match="no version is declared for the event type 'ledger.something.new'",
        ):
            envelope_of(row)
