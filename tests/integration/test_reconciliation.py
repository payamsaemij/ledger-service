"""Reconciliation against real PostgreSQL.

The unit tests pin what the use case does with the answers; these show what
the questions mean against real rows. A ledger everything reached through
its use cases reconciles clean. Then each rule is broken on purpose — with
raw SQL, past the guards the database has — and is seen to be reported
under that rule; and the one repair that is ever right to make is seen to
make the ledger consistent again.
"""

import threading
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import text

from app.application.ledger.commands.capture_reservation import (
    CaptureReservationCommand,
    CaptureReservationHandler,
)
from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.application.ledger.commands.post_operation import (
    PostOperationCommand,
    PostOperationHandler,
)
from app.application.ledger.commands.release_reservation import ReleaseReservationHandler
from app.application.ledger.commands.reserve_funds import ReserveFundsCommand, ReserveFundsHandler
from app.application.ledger.commands.reverse_entry import ReverseEntryCommand, ReverseEntryHandler
from app.application.ledger.events.account_events import AccountLifecycleHandler
from app.application.ledger.events.ports import Failure
from app.application.ledger.maintenance.expire_reservations import ExpireReservationsHandler
from app.application.ledger.maintenance.rebuild_balances import RebuildBalancesHandler
from app.application.ledger.maintenance.reconcile import (
    AVAILABLE_FLOOR,
    BALANCE_PROJECTION,
    BALANCED_ENTRIES,
    CHECKS,
    OPERATION_LINK,
    PROVISIONING_ANNOUNCEMENTS,
    RESERVATION_TRACE,
    RESERVED_PROJECTION,
    TRIAL_BALANCE,
    Finding,
    ReconcileLedgerHandler,
)
from app.application.ledger.ports import InTransit, LedgerCounts, ProjectionGap, UnbalancedEntry
from app.domain.ledger import (
    AccountReference,
    Direction,
    ExternalTransferPosting,
    LoanDisbursementPosting,
    LoanRepaymentPosting,
    OperationId,
    TransferPosting,
)
from app.infrastructure.db.repositories.dead_letter_event import SqlAlchemyDeadLetterStore
from app.infrastructure.db.repositories.outbox_event import SqlAlchemyEventOutbox
from app.infrastructure.db.repositories.reconciliation import SqlAlchemyReconciliationQueries
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from tests.support.database import ALL_TABLES, count
from tests.support.events import (
    CAROLS_NUMBER,
    account_opened,
    at,
    deliver,
    given_up_on,
)
from tests.support.ledger import ALICE, BOB, CASH, irr, line, transfer_lines
from tests.support.schema import read_row, write
from tests.support.world import open_world

PROVISIONED = "ledger.account.provisioned"
JUSTIFICATION = ("sent twice", "transfer-service")
INSERT_ENTRY = (
    "INSERT INTO journal_entries (entry_id, operation_id, currency, posted_at)"
    " VALUES (:entry, :operation, 'IRR', now())"
)
INSERT_LINE = (
    "INSERT INTO journal_lines (entry_id, posted_at, line_no, account_reference, direction, amount)"
    " VALUES (:entry, now(), :number, :account, :direction, :amount)"
)
INSERT_OPERATION = (
    "INSERT INTO posting_operations (operation_id, request_fingerprint, recorded_at,"
    " journal_entry_id) VALUES (:operation, :fingerprint, now(), :entry)"
)
INSERT_RESERVATION = (
    "INSERT INTO reservations (reservation_id, account_reference, operation_id,"
    " request_fingerprint, amount, status, expires_at, created_at)"
    " VALUES (:id, :account, :operation, :fingerprint, :amount, 'ACTIVE',"
    " now() + interval '1 hour', now())"
)
INSERT_ACCOUNT = (
    "INSERT INTO ledger_accounts (reference, control_code, normal_balance, currency, balance,"
    " status, bank_account_id) VALUES (:reference, '2100', 'CREDIT', 'IRR', 0, 'ACTIVE', :bank)"
)
INSERT_ANNOUNCEMENT = (
    "INSERT INTO outbox_events (event_id, event_type, aggregate_id, payload)"
    " VALUES (:id, 'ledger.account.provisioned', :bank, '{}')"
)
STRAPPED = AccountReference("903019700101123450")


def _queries(session_factory) -> SqlAlchemyReconciliationQueries:
    return SqlAlchemyReconciliationQueries(session_factory)


def _reconcile(session_factory):
    return ReconcileLedgerHandler(_queries(session_factory)).reconcile()


def _finding(report, check: str) -> Finding:
    (found,) = [finding for finding in report.findings if finding.check == check]
    return found


def _hold(uow_factory, operation_id: str, amount: int):
    return (
        ReserveFundsHandler(uow_factory())
        .handle(
            ReserveFundsCommand(
                OperationId(operation_id),
                ALICE,
                irr(amount),
                datetime.now(UTC) + timedelta(hours=1),
            )
        )
        .reservation.reservation_id
    )


def _a_busy_ledger(uow_factory) -> None:
    """Everything the ledger does, done the way it is done: through its use cases."""
    open_world(uow_factory)  # the funding entry: cash -> Alice 1,000
    reversed_ = PostJournalHandler(uow_factory()).handle(
        PostJournalCommand(OperationId("transfer-1:execute"), transfer_lines())
    )
    ReverseEntryHandler(uow_factory()).handle(
        ReverseEntryCommand(
            OperationId("transfer-1:reverse"), reversed_.operation_id, *JUSTIFICATION
        )
    )
    operations = PostOperationHandler(uow_factory())
    operations.handle(
        PostOperationCommand(
            OperationId("transfer-2:execute"), TransferPosting(ALICE, BOB, irr(100), irr(25))
        )
    )
    operations.handle(
        PostOperationCommand(
            OperationId("transfer-3:execute"), ExternalTransferPosting(ALICE, irr(200), irr(5))
        )
    )
    operations.handle(
        PostOperationCommand(OperationId("loan-1:disburse"), LoanDisbursementPosting(BOB, irr(500)))
    )
    operations.handle(
        PostOperationCommand(
            OperationId("loan-1:repayment-1"), LoanRepaymentPosting(BOB, irr(100), irr(10))
        )
    )
    operations.handle(  # refused: Alice cannot afford it
        PostOperationCommand(
            OperationId("too-big:execute"), TransferPosting(ALICE, BOB, irr(10_000_000), irr(0))
        )
    )
    CaptureReservationHandler(uow_factory()).handle(
        CaptureReservationCommand(
            _hold(uow_factory, "hold-1", 100),
            (line(ALICE, Direction.DEBIT, 40), line(BOB, Direction.CREDIT, 40)),
        )
    )
    ReleaseReservationHandler(uow_factory()).handle(_hold(uow_factory, "hold-2", 50), reason="done")
    _hold(uow_factory, "hold-3", 30)
    ExpireReservationsHandler(uow_factory).handle(now=datetime.now(UTC) + timedelta(hours=2))


class TestALedgerThatWasOnlyEverPostedTo:
    def test_it_reconciles_clean(self, uow_factory, session_factory) -> None:
        _a_busy_ledger(uow_factory)

        report = _reconcile(session_factory)

        assert report.consistent
        assert [(finding.check, finding.violations) for finding in report.findings] == [
            (check, 0) for check in CHECKS
        ]
        assert report.in_transit == InTransit(balance=200, transfers=1)
        backlogs = report.backlogs
        assert (backlogs.outbox_pending, backlogs.outbox_abandoned, backlogs.deferred_waiting) == (
            0,
            0,
            0,
        )
        assert (backlogs.dead_letters_waiting, backlogs.dead_letters_waiting_since) == ({}, None)
        assert (backlogs.outbox_pending_since, backlogs.deferred_waiting_since) == (None, None)

    def test_the_report_says_how_much_was_reconciled(self, uow_factory, session_factory) -> None:
        _a_busy_ledger(uow_factory)

        counts = _reconcile(session_factory).counts

        assert counts == LedgerCounts(
            accounts=7,  # two customers and the ledger's own five
            journal_entries=8,  # the funding, six postings and one reversal
            journal_lines=21,
            posting_operations={"POSTED": 8, "INSUFFICIENT_FUNDS": 1},
            reservations={"CAPTURED": 1, "RELEASED": 1, "EXPIRED": 1},
            dead_letters_replayed=0,
            outbox_published_after_retry=0,
        )


class TestABalanceThatDrifted:
    def test_it_is_reported_with_both_numbers_and_unbalances_the_books(
        self, uow_factory, session_factory, engine
    ) -> None:
        open_world(uow_factory)
        write(
            engine,
            "UPDATE ledger_accounts SET balance = balance + 500 WHERE reference = :r",
            {"r": str(ALICE)},
        )

        report = _reconcile(session_factory)

        assert _finding(report, BALANCE_PROJECTION) == Finding(BALANCE_PROJECTION, 1, (str(ALICE),))
        assert _queries(session_factory).projection_gaps() == (
            ProjectionGap(ALICE, 1_500, 1_000, 0, 0, 0),
        )
        # What Alice's account says the ledger owes her grew by 500 that nothing accounts for.
        assert _finding(report, TRIAL_BALANCE) == Finding(TRIAL_BALANCE, 1, ("IRR: -500",))
        assert [finding.check for finding in report.broken] == [BALANCE_PROJECTION, TRIAL_BALANCE]

    def test_rebuilding_the_projections_from_the_journal_is_the_repair(
        self, uow_factory, session_factory, engine
    ) -> None:
        open_world(uow_factory)
        write(
            engine,
            "UPDATE ledger_accounts SET balance = 500 WHERE reference = :r",
            {"r": str(ALICE)},
        )
        assert not _reconcile(session_factory).consistent

        repaired = RebuildBalancesHandler(uow_factory()).rebuild()

        assert [gap.account for gap in repaired] == [ALICE]
        stored = read_row(
            engine, "SELECT balance FROM ledger_accounts WHERE reference = :r", {"r": str(ALICE)}
        )
        assert stored == (1_000,)
        assert _reconcile(session_factory).consistent


class TestAReservedAmountThatDrifted:
    def test_it_is_reported_alone(self, uow_factory, session_factory, engine) -> None:
        open_world(uow_factory)
        _hold(uow_factory, "hold-1", 100)
        write(
            engine,
            "UPDATE ledger_accounts SET reserved = 50 WHERE reference = :r",
            {"r": str(ALICE)},
        )

        report = _reconcile(session_factory)

        assert report.broken == (Finding(RESERVED_PROJECTION, 1, (str(ALICE),)),)


class TestAnAccountBelowItsFloor:
    def test_it_is_reported_by_what_its_lines_say_it_has(
        self, uow_factory, session_factory, engine
    ) -> None:
        """A row cannot be stored below its floor; its lines can put the account there."""
        open_world(uow_factory)
        write(
            engine,
            "INSERT INTO ledger_accounts (reference, control_code, normal_balance, currency,"
            " balance, min_balance, status) VALUES (:reference, '2100', 'CREDIT', 'IRR', 600,"
            " 550, 'ACTIVE')",
            {"reference": str(STRAPPED)},
        )
        _an_entry_by_hand(engine, ((CASH, "DEBIT", 600), (STRAPPED, "CREDIT", 600)))
        _an_entry_by_hand(engine, ((STRAPPED, "DEBIT", 100), (BOB, "CREDIT", 100)))

        report = _reconcile(session_factory)  # its lines now add up to 500, under a floor of 550

        assert _finding(report, AVAILABLE_FLOOR) == Finding(AVAILABLE_FLOOR, 1, (str(STRAPPED),))
        (gap,) = [
            gap for gap in _queries(session_factory).projection_gaps() if gap.account == STRAPPED
        ]
        assert gap == ProjectionGap(STRAPPED, 600, 500, 0, 0, 550)


def _an_entry_by_hand(engine, legs: tuple) -> tuple:
    """A balanced entry written with raw SQL, in one transaction.

    No operation record claims it.
    """
    entry, operation_id = uuid4(), f"{uuid4()}:execute"
    with engine.begin() as connection:
        connection.execute(text(INSERT_ENTRY), {"entry": entry, "operation": operation_id})
        for number, (account, direction, amount) in enumerate(legs, start=1):
            connection.execute(
                text(INSERT_LINE),
                _line_of(entry, number, account, direction, amount),
            )
    return entry, operation_id


def _an_entry_that_does_not_balance(engine, legs: tuple | None) -> tuple:
    """An entry the database's own guard would refuse at commit.

    Written with that one guard switched off; every other guard still holds
    (an amount is positive, a line carries its entry's posting time). The
    guard is switched off and on again in transactions of their own: a
    constraint trigger with events pending cannot be altered.
    """
    write(engine, "ALTER TABLE journal_lines DISABLE TRIGGER journal_lines_balanced", {})
    try:
        entry, operation_id = uuid4(), f"{uuid4()}:execute"
        write(engine, INSERT_ENTRY, {"entry": entry, "operation": operation_id})
        posted_at = read_row(
            engine,
            "SELECT posted_at FROM journal_entries WHERE entry_id = :entry",
            {"entry": entry},
        )[0]
        for number, (account, direction, amount) in enumerate(legs or (), start=1):
            write(
                engine,
                INSERT_LINE.replace("now()", ":posted"),
                {**_line_of(entry, number, account, direction, amount), "posted": posted_at},
            )
    finally:
        write(engine, "ALTER TABLE journal_lines ENABLE TRIGGER journal_lines_balanced", {})
    return entry, operation_id


def _line_of(entry, number: int, account, direction: str, amount: int) -> dict:
    return {
        "entry": entry,
        "number": number,
        "account": str(account),
        "direction": direction,
        "amount": amount,
    }


class TestUnbalancedEntries:
    def test_an_entry_whose_sides_do_not_add_up_is_reported_with_what_they_do(
        self, uow_factory, session_factory, engine
    ) -> None:
        open_world(uow_factory)
        entry, operation_id = _an_entry_that_does_not_balance(
            engine, ((ALICE, "DEBIT", 100), (BOB, "CREDIT", 90))
        )

        report = _reconcile(session_factory)

        assert _queries(session_factory).unbalanced_entries() == (
            UnbalancedEntry(entry, operation_id, 100, 90),
        )
        assert _finding(report, BALANCED_ENTRIES) == Finding(BALANCED_ENTRIES, 1, (str(entry),))

    def test_an_entry_without_any_lines_is_reported_too(
        self, uow_factory, session_factory, engine
    ) -> None:
        open_world(uow_factory)
        entry, operation_id = _an_entry_that_does_not_balance(engine, None)

        assert _queries(session_factory).unbalanced_entries() == (
            UnbalancedEntry(entry, operation_id, 0, 0),
        )
        assert _finding(_reconcile(session_factory), BALANCED_ENTRIES).violations == 1


class TestEntriesAndTheirOperations:
    def test_an_entry_no_operation_claims_is_reported_and_nothing_else_is(
        self, uow_factory, session_factory, engine
    ) -> None:
        open_world(uow_factory)
        entry, _ = _an_entry_by_hand(engine, ((ALICE, "DEBIT", 10), (BOB, "CREDIT", 10)))
        for reference, movement in (
            (ALICE, "- 10"),
            (BOB, "+ 10"),
        ):  # so only the missing record is wrong
            write(
                engine,
                f"UPDATE ledger_accounts SET balance = balance {movement} WHERE reference = :r",
                {"r": str(reference)},
            )

        report = _reconcile(session_factory)

        assert report.broken == (Finding(OPERATION_LINK, 1, (f"entry {entry} has no operation",)),)

    def test_an_operation_record_that_points_at_another_operations_entry(
        self, uow_factory, session_factory, engine
    ) -> None:
        open_world(uow_factory)
        posted = PostJournalHandler(uow_factory()).handle(
            PostJournalCommand(OperationId("transfer-1:execute"), transfer_lines())
        )
        write(
            engine,
            INSERT_OPERATION,
            {
                "operation": "ghost:execute",
                "fingerprint": "a" * 64,
                "entry": posted.journal_entry_id,
            },
        )

        report = _reconcile(session_factory)

        assert report.broken == (
            Finding(
                OPERATION_LINK, 1, ("operation ghost:execute points at another operation's entry",)
            ),
        )


class TestHoldsAndTheirAuditTrail:
    def test_a_hold_that_has_no_audit_trail(self, uow_factory, session_factory, engine) -> None:
        open_world(uow_factory)
        reservation_id = uuid4()
        write(
            engine,
            INSERT_RESERVATION,
            {
                "id": reservation_id,
                "account": str(ALICE),
                "operation": f"{uuid4()}",
                "fingerprint": "a" * 64,
                "amount": 10,
            },
        )
        write(
            engine,
            "UPDATE ledger_accounts SET reserved = 10 WHERE reference = :r",
            {"r": str(ALICE)},
        )

        report = _reconcile(session_factory)

        assert report.broken == (Finding(RESERVATION_TRACE, 1, (str(reservation_id),)),)

    def test_a_hold_whose_latest_change_claims_it_ended(
        self, uow_factory, session_factory, engine
    ) -> None:
        open_world(uow_factory)
        reservation_id = _hold(uow_factory, "hold-1", 100)
        write(
            engine,
            "INSERT INTO reservation_status_history"
            " (reservation_id, account_reference, from_status,"
            " to_status, amount, changed_at)"
            " VALUES (:id, :account, 'ACTIVE', 'RELEASED', 100, now() + interval '1 second')",
            {"id": reservation_id, "account": str(ALICE)},
        )

        report = _reconcile(session_factory)

        assert report.broken == (Finding(RESERVATION_TRACE, 1, (str(reservation_id),)),)


class TestAccountsAndTheirAnnouncements:
    def _an_account_opened_by_event(self, session_factory):
        bank_account_id = uuid4()
        handler = AccountLifecycleHandler(lambda: SqlAlchemyUnitOfWork(session_factory))
        deliver(handler, account_opened(bank_account_id, CAROLS_NUMBER, occurred_at=at(0)))
        return bank_account_id

    def test_an_account_held_but_never_announced(
        self, uow_factory, session_factory, engine
    ) -> None:
        open_world(uow_factory)
        self._an_account_opened_by_event(session_factory)  # so the outbox covers the account below
        bank_account_id = uuid4()
        write(engine, INSERT_ACCOUNT, {"reference": str(STRAPPED), "bank": bank_account_id})

        report = _reconcile(session_factory)

        assert report.broken == (
            Finding(
                PROVISIONING_ANNOUNCEMENTS,
                1,
                (f"bank account {bank_account_id} is held but was never announced",),
            ),
        )

    def test_an_announcement_of_an_account_the_ledger_does_not_hold(
        self, uow_factory, session_factory, engine
    ) -> None:
        open_world(uow_factory)
        ghost = uuid4()
        write(engine, INSERT_ANNOUNCEMENT, {"id": uuid4(), "bank": ghost})

        report = _reconcile(session_factory)

        assert report.broken == (
            Finding(
                PROVISIONING_ANNOUNCEMENTS,
                1,
                (f"bank account {ghost} is announced but not held",),
            ),
        )

    def test_an_account_announced_more_than_once(
        self, uow_factory, session_factory, engine
    ) -> None:
        open_world(uow_factory)
        bank_account_id = self._an_account_opened_by_event(session_factory)
        write(engine, INSERT_ANNOUNCEMENT, {"id": uuid4(), "bank": bank_account_id})

        report = _reconcile(session_factory)

        assert report.broken == (
            Finding(
                PROVISIONING_ANNOUNCEMENTS,
                1,
                (f"bank account {bank_account_id} is announced more than once",),
            ),
        )

    def test_an_account_older_than_the_oldest_announcement_kept_is_not_judged(
        self, uow_factory, session_factory, engine
    ) -> None:
        """Pruning published announcements must not make every old account look unannounced."""
        open_world(uow_factory)
        bank_account_id = uuid4()
        write(engine, INSERT_ACCOUNT, {"reference": str(STRAPPED), "bank": bank_account_id})
        write(
            engine,
            "UPDATE ledger_accounts SET created_at = now() - interval '1 day'"
            " WHERE bank_account_id = :bank",
            {"bank": bank_account_id},
        )
        self._an_account_opened_by_event(session_factory)  # the oldest announcement kept is newer

        assert _queries(session_factory).provisioning_gaps().held_not_announced == ()
        assert _reconcile(session_factory).consistent


class TestWhatWaits:
    def test_it_is_counted_and_dated_without_counting_against_the_ledger(
        self, uow_factory, session_factory
    ) -> None:
        open_world(uow_factory)
        with uow_factory() as uow:
            uow.events.record("ledger.account.closing", uuid4(), {})
            uow.events.record("ledger.account.closing", uuid4(), {})
            uow.commit()
        outbox = SqlAlchemyEventOutbox(session_factory)
        first, _ = outbox.fetch_unpublished(10)
        outbox.abandon(first.event_id, "the broker refused the record")
        dead_letters = SqlAlchemyDeadLetterStore(session_factory)
        for offset, failure in enumerate(
            (Failure.UNPROCESSABLE, Failure.RETRIES_EXHAUSTED, Failure.UNPROCESSABLE)
        ):
            dead_letters.record(
                given_up_on("not json", failure=failure, reason="why", offset=offset)
            )
        *_, last = dead_letters.pending(10)
        dead_letters.mark_replayed(last.dead_letter_id)
        with uow_factory() as uow:
            uow.deferred.add(uuid4(), account_id=uuid4(), occurred_at=at(0), payload={})
            uow.commit()

        report = _reconcile(session_factory)

        assert report.consistent  # waiting is not being wrong
        backlogs = report.backlogs
        assert (backlogs.outbox_pending, backlogs.outbox_abandoned) == (1, 1)
        assert backlogs.outbox_pending_since is not None
        assert backlogs.dead_letters_waiting == {"UNPROCESSABLE": 1, "RETRIES_EXHAUSTED": 1}
        assert backlogs.dead_letters_waiting_since is not None
        assert (backlogs.deferred_waiting, backlogs.deferred_waiting_since is not None) == (1, True)
        assert report.counts.dead_letters_replayed == 1

    def test_money_in_transit_is_what_the_rail_owes_a_settlement_for(
        self, uow_factory, session_factory
    ) -> None:
        open_world(uow_factory)
        sent = PostOperationHandler(uow_factory()).handle(
            PostOperationCommand(
                OperationId("transfer-3:execute"), ExternalTransferPosting(ALICE, irr(200), irr(5))
            )
        )
        assert _queries(session_factory).in_transit() == InTransit(balance=200, transfers=1)

        ReverseEntryHandler(uow_factory()).handle(
            ReverseEntryCommand(
                OperationId("transfer-3:reverse"), sent.operation_id, *JUSTIFICATION
            )
        )

        assert _queries(session_factory).in_transit() == InTransit(balance=0, transfers=1)


class TestTheQuestionsThemselves:
    def test_they_are_not_held_up_by_a_lock_someone_else_holds(
        self, uow_factory, session_factory, engine
    ) -> None:
        open_world(uow_factory)
        answered: list = []
        with engine.connect() as blocker:
            blocker.execute(
                text("SELECT reference FROM ledger_accounts WHERE reference = :r FOR UPDATE"),
                {"r": str(ALICE)},
            )
            asking = threading.Thread(target=lambda: answered.append(_reconcile(session_factory)))
            asking.start()
            asking.join(timeout=10)

            assert not asking.is_alive(), (
                "reconciliation waited for a lock another transaction holds"
            )
            assert answered[0].consistent
            blocker.rollback()

    def test_they_change_nothing(self, uow_factory, session_factory, engine) -> None:
        _a_busy_ledger(uow_factory)
        tables = [name.strip() for name in ALL_TABLES.split(",")]
        alice = "SELECT balance, reserved FROM ledger_accounts WHERE reference = :r"
        before = {table: count(engine, table) for table in tables}
        alice_before = read_row(engine, alice, {"r": str(ALICE)})

        ReconcileLedgerHandler(_queries(session_factory)).reconcile()

        assert {table: count(engine, table) for table in tables} == before
        assert read_row(engine, alice, {"r": str(ALICE)}) == alice_before
