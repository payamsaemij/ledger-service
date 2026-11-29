"""AccountLifecycleHandler — the ledger following Account Service (in-memory ports).

The PostgreSQL-backed guarantees (the inbox's unique key, the deferred
events' order, the triggers) are covered by the integration suite; these
tests pin the use case's own logic: what each event does to the ledger's
accounts, what the ledger announces, and how it answers a redelivered, a
stale or a too-early event.

The handler takes a message as it comes off the topic, so every test
starts from what Account Service sends.
"""

from uuid import UUID, uuid4

import pytest

from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.exceptions import (
    ConflictingAccountEventError,
    MalformedEventError,
    UnprocessableEventError,
)
from app.application.ledger.posting import PostingVerdict
from app.domain.ledger import (
    CUSTOMER_DEPOSITS_CONTROL,
    AccountReference,
    Direction,
    LedgerAccount,
    LedgerAccountStatus,
    default_chart,
)
from tests.support.events import (
    ALICES_NUMBER,
    CAROLS_NUMBER,
    account_opened,
    account_status_changed,
    at,
    deliver,
)
from tests.support.ledger import CASH, irr, line, operation
from tests.unit.application.fakes import InMemoryStore, InMemoryUnitOfWork

HANDLER = "ledger.account-lifecycle"


def _ledger() -> tuple[InMemoryStore, AccountLifecycleHandler]:
    """A ledger that holds none of the bank accounts yet."""
    store = InMemoryStore()
    return store, AccountLifecycleHandler(lambda: InMemoryUnitOfWork(store))


def _account(store: InMemoryStore, number: str = ALICES_NUMBER) -> LedgerAccount:
    return store.accounts[AccountReference(number)]


def _announced(store: InMemoryStore) -> list[tuple[str, dict]]:
    """What the ledger recorded in its outbox: (event type, payload)."""
    return [(event_type, payload) for event_type, _, payload in store.outbox]


def _id_of(message: dict) -> UUID:
    return UUID(str(message["event_id"]))


def _activated(handler: AccountLifecycleHandler, bank_account: UUID) -> None:
    deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))
    deliver(
        handler,
        account_status_changed(
            bank_account, "ACTIVE", previous_status="PENDING_ACTIVATION", occurred_at=at(30)
        ),
    )


def _fund(store: InMemoryStore, number: str, amount: int) -> None:
    """Money reaches the account the only way it can: through the journal."""
    store.accounts.setdefault(CASH, LedgerAccount.provision(CASH, default_chart()))
    posted = PostJournalHandler(InMemoryUnitOfWork(store)).handle(
        PostJournalCommand(
            operation(),
            (line(CASH, Direction.DEBIT, amount), line(AccountReference(number), Direction.CREDIT, amount)),
        )
    )
    assert posted.verdict is PostingVerdict.POSTED


class TestAnAccountIsOpened:
    def test_it_gets_its_ledger_account_filed_under_its_number(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()

        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))

        account = _account(store)
        assert account.bank_account_id == bank_account
        assert account.status is LedgerAccountStatus.PENDING_ACTIVATION
        assert account.status_changed_at == at(0)
        assert account.balance == irr(0)
        assert (account.control_code, account.normal_balance) == (
            CUSTOMER_DEPOSITS_CONTROL,
            Direction.CREDIT,
        )

    def test_the_ledger_announces_that_it_provisioned_the_account(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()

        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))

        assert _announced(store) == [
            (
                "ledger.account.provisioned",
                {
                    "account_id": str(bank_account),
                    "account_number": ALICES_NUMBER,
                    "control_code": CUSTOMER_DEPOSITS_CONTROL,
                },
            )
        ]
        assert store.outbox[0][1] == bank_account  # the topic key: one account, one order

    def test_an_opening_the_ledger_cannot_act_on_is_reported_and_never_retried(self) -> None:
        """The same report would fail the same way again, so it is not kept."""
        store, handler = _ledger()
        bank_account = uuid4()
        message = account_opened(bank_account, "not a number!", occurred_at=at(0))

        deliver(handler, message)
        deliver(handler, message)

        assert store.accounts == {}
        ((announced, payload),) = _announced(store)
        assert announced == "ledger.account.provisioning_failed"
        assert (payload["account_id"], payload["account_number"]) == (
            str(bank_account),
            "not a number!",
        )
        assert "invalid account reference" in payload["reason"]
        assert _id_of(message) in store.processed  # it will not be read again

    def test_the_same_opening_reported_again_provisions_once(self) -> None:
        """Two ids for one opening — the first was lost with the ledger's inbox, say."""
        store, handler = _ledger()
        bank_account = uuid4()

        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))
        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))

        assert list(store.accounts) == [AccountReference(ALICES_NUMBER)]
        assert _announced(store) == _announced(store)[:1]
        assert len(store.processed) == 2  # both ids are remembered, so neither is read again

    @pytest.mark.parametrize(
        ("number", "account"),
        [(ALICES_NUMBER, "another"), (CAROLS_NUMBER, "the same")],
        ids=["same number, another bank account", "same bank account, another number"],
    )
    def test_an_opening_that_contradicts_the_ledger_is_left_for_a_person(
        self, number: str, account: str
    ) -> None:
        store, handler = _ledger()
        bank_account = uuid4()
        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))
        contradiction = account_opened(
            uuid4() if account == "another" else bank_account, number, occurred_at=at(1)
        )

        with pytest.raises(ConflictingAccountEventError, match="contradicts the ledger") as refused:
            deliver(handler, contradiction)
        # The event's own fault: the consumer dead-letters it at once instead of retrying it.
        assert isinstance(refused.value, UnprocessableEventError)

        # Nothing of it survives: not an account, not an announcement, not a memory.
        assert list(store.accounts) == [AccountReference(ALICES_NUMBER)]
        assert len(store.outbox) == 1
        assert _id_of(contradiction) not in store.processed

    def test_an_event_of_a_type_the_ledger_does_not_act_on_is_remembered_and_ignored(self) -> None:
        store, handler = _ledger()
        message = account_status_changed(uuid4(), "ACTIVE", previous_status=None, occurred_at=at(0))
        message["event_type"] = "account.holders.changed"

        deliver(handler, message)

        assert (store.accounts, store.outbox, store.deferred) == ({}, [], {})
        assert store.processed[_id_of(message)] == (HANDLER, "ignored event_type 'account.holders.changed'")


class TestAStatusIsReported:
    def test_it_becomes_the_account_status(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()
        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))

        deliver(
            handler,
            account_status_changed(
                bank_account, "ACTIVE", previous_status="PENDING_ACTIVATION", occurred_at=at(60)
            ),
        )

        account = _account(store)
        assert (account.status, account.status_changed_at) == (LedgerAccountStatus.ACTIVE, at(60))
        assert [event_type for event_type, _, _ in store.outbox] == ["ledger.account.provisioned"]

    def test_a_report_after_a_gap_is_applied_as_it_stands(self) -> None:
        """The activation in between never arrived: Account Service's latest word wins."""
        store, handler = _ledger()
        bank_account = uuid4()
        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))

        deliver(
            handler,
            account_status_changed(
                bank_account, "BLOCKED", previous_status="ACTIVE", occurred_at=at(90)
            ),
        )

        assert _account(store).status is LedgerAccountStatus.BLOCKED

    def test_a_redelivered_event_changes_nothing_twice(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()
        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))
        message = account_status_changed(
            bank_account, "FROZEN", previous_status="PENDING_ACTIVATION", occurred_at=at(30)
        )

        deliver(handler, message)
        deliver(handler, message)

        assert _account(store).status is LedgerAccountStatus.FROZEN
        assert list(store.processed.values()).count((HANDLER, "reported FROZEN")) == 1

    def test_a_report_older_than_the_last_change_is_ignored(self) -> None:
        """A freeze was announced, then an older activation was redelivered."""
        store, handler = _ledger()
        bank_account = uuid4()
        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))
        deliver(
            handler,
            account_status_changed(
                bank_account, "FROZEN", previous_status="PENDING_ACTIVATION", occurred_at=at(30)
            ),
        )
        stale = account_status_changed(
            bank_account, "ACTIVE", previous_status="PENDING_ACTIVATION", occurred_at=at(10)
        )

        deliver(handler, stale)

        account = _account(store)
        assert (account.status, account.status_changed_at) == (LedgerAccountStatus.FROZEN, at(30))
        assert _id_of(stale) in store.processed  # read once; it will not be read again

    def test_a_status_the_ledger_does_not_know_is_refused(self) -> None:
        """A status Account Service may add one day: reported, never guessed at."""
        store, handler = _ledger()
        bank_account = uuid4()
        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))
        future = account_status_changed(
            bank_account, "DORMANT", previous_status="PENDING_ACTIVATION", occurred_at=at(30)
        )

        with pytest.raises(MalformedEventError, match="DORMANT") as refused:
            deliver(handler, future)
        assert isinstance(refused.value, UnprocessableEventError)  # dead-lettered at once, never retried

        assert _id_of(future) not in store.processed  # left for the consumer to report
        assert _account(store).status is LedgerAccountStatus.PENDING_ACTIVATION

    def test_a_close_with_funds_left_announces_that_the_account_is_closing(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()
        _activated(handler, bank_account)
        _fund(store, ALICES_NUMBER, 100)

        deliver(
            handler,
            account_status_changed(
                bank_account, "CLOSED", previous_status="ACTIVE", occurred_at=at(60)
            ),
        )

        assert _account(store).status is LedgerAccountStatus.CLOSING
        assert _announced(store)[-1] == (
            "ledger.account.closing",
            {
                "account_id": str(bank_account),
                "account_number": ALICES_NUMBER,
                "balance": 100,
                "currency": "IRR",
            },
        )

    def test_a_close_with_nothing_left_in_the_account_is_not_announced(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()
        _activated(handler, bank_account)

        deliver(
            handler,
            account_status_changed(
                bank_account, "CLOSED", previous_status="ACTIVE", occurred_at=at(60)
            ),
        )

        assert _account(store).status is LedgerAccountStatus.CLOSED
        assert [event_type for event_type, _, _ in store.outbox] == ["ledger.account.provisioned"]

    def test_nothing_reopens_an_account_that_is_closed(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()
        _activated(handler, bank_account)
        deliver(
            handler,
            account_status_changed(
                bank_account, "CLOSED", previous_status="ACTIVE", occurred_at=at(60)
            ),
        )
        late = account_status_changed(
            bank_account, "ACTIVE", previous_status="FROZEN", occurred_at=at(90)
        )

        deliver(handler, late)

        assert _account(store).status is LedgerAccountStatus.CLOSED
        assert _id_of(late) in store.processed  # read once; it will not be read again


class TestAnEventArrivesTooEarly:
    def test_a_status_event_for_an_account_the_ledger_does_not_have_waits(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()
        message = account_status_changed(
            bank_account, "ACTIVE", previous_status="PENDING_ACTIVATION", occurred_at=at(30)
        )

        deliver(handler, message)

        assert (store.accounts, store.outbox) == ({}, [])
        (waiting,) = [holder.event for holder in store.deferred.values()]
        assert (waiting.event_id, waiting.account_id, waiting.occurred_at) == (
            _id_of(message),
            bank_account,
            at(30),
        )
        assert _id_of(message) in store.processed  # and it is not kept twice

    def test_a_waiting_event_is_not_kept_twice(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()
        message = account_status_changed(
            bank_account, "ACTIVE", previous_status="PENDING_ACTIVATION", occurred_at=at(30)
        )

        deliver(handler, message)
        deliver(handler, message)

        assert list(store.deferred) == [_id_of(message)]

    def test_the_waiting_events_are_applied_when_the_opening_arrives(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()
        activation = account_status_changed(
            bank_account, "ACTIVE", previous_status="PENDING_ACTIVATION", occurred_at=at(30)
        )
        deliver(handler, activation)

        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))

        account = _account(store)
        assert (account.status, account.status_changed_at) == (LedgerAccountStatus.ACTIVE, at(30))
        applied = store.deferred[_id_of(activation)]
        assert (applied.applied, applied.note) == (True, "PENDING_ACTIVATION -> ACTIVE")
        assert [event_type for event_type, _, _ in store.outbox] == ["ledger.account.provisioned"]

    def test_waiting_events_are_applied_in_the_order_they_happened(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()
        for second, status in ((90, "BLOCKED"), (30, "ACTIVE"), (60, "FROZEN")):
            deliver(
                handler,
                account_status_changed(
                    bank_account, status, previous_status="…", occurred_at=at(second)
                ),
            )

        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0)))

        account = _account(store)
        assert (account.status, account.status_changed_at) == (LedgerAccountStatus.BLOCKED, at(90))
        notes = [holder.note for holder in store.deferred.values()]
        assert sorted(notes) == sorted(
            ["PENDING_ACTIVATION -> ACTIVE", "ACTIVE -> FROZEN", "FROZEN -> BLOCKED"]
        )

    def test_a_waiting_event_older_than_the_opening_is_skipped_when_it_is_applied(self) -> None:
        store, handler = _ledger()
        bank_account = uuid4()
        too_old = account_status_changed(
            bank_account, "ACTIVE", previous_status=None, occurred_at=at(3)
        )
        deliver(handler, too_old)

        deliver(handler, account_opened(bank_account, ALICES_NUMBER, occurred_at=at(5)))

        account = _account(store)
        assert (account.status, account.status_changed_at) == (
            LedgerAccountStatus.PENDING_ACTIVATION,
            at(5),
        )
        applied = store.deferred[_id_of(too_old)]
        assert applied.applied is True and "ignored" in applied.note

    def test_waiting_events_of_other_accounts_keep_waiting(self) -> None:
        store, handler = _ledger()
        alices, carols = uuid4(), uuid4()
        deliver(
            handler,
            account_status_changed(carols, "ACTIVE", previous_status=None, occurred_at=at(30)),
        )

        deliver(handler, account_opened(alices, ALICES_NUMBER, occurred_at=at(0)))

        assert _account(store).status is LedgerAccountStatus.PENDING_ACTIVATION
        (waiting,) = store.deferred.values()
        assert waiting.event.account_id == carols and waiting.applied is False


class TestWhatSurvivesAFailure:
    def test_an_event_whose_transaction_fails_leaves_no_trace_and_comes_back(self) -> None:
        """The database went down mid-event: the next delivery starts clean."""
        store, handler = _ledger()
        bank_account = uuid4()
        message = account_opened(bank_account, ALICES_NUMBER, occurred_at=at(0))

        def database_goes_down() -> None:
            raise RuntimeError("database connection lost")

        store.before_commit = database_goes_down
        with pytest.raises(RuntimeError, match="connection lost"):
            deliver(handler, message)

        assert (store.accounts, store.outbox, store.processed, store.deferred) == ({}, [], {}, {})
        store.before_commit = None
        deliver(handler, message)

        assert list(store.accounts) == [AccountReference(ALICES_NUMBER)]
        assert len(store.outbox) == 1
        assert list(store.processed) == [_id_of(message)]
