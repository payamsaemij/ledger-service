"""The posting use case against real PostgreSQL: one transaction, all or nothing.

The unit tests prove the use case's logic against in-memory fakes; these
prove the same behaviour survives the database: what is committed lands
together, what is not committed leaves no trace (and stays invisible to
everyone else until it commits), the operation-id uniqueness really stops
the loser of a race, and a write based on an out-of-date read is refused.
"""

import pytest
from sqlalchemy import text

from app.application.ledger.ports import (
    ConcurrentUpdateError,
    OperationAlreadyRecordedError,
)
from app.application.ledger.post_journal import (
    PostingVerdict,
    PostJournalCommand,
    PostJournalHandler,
)
from app.domain.ledger import (
    Direction,
    JournalEntry,
    PostingOperation,
    RejectionReason,
    RequestFingerprint,
    apply_entry,
)
from tests.support.database import balance, count
from tests.support.ledger import (
    ALICE,
    BOB,
    CASH,
    FEE,
    blocked,
    irr,
    line,
    operation,
    transfer_lines,
)
from tests.support.world import open_world, unfunded


def _handler(uow_factory) -> PostJournalHandler:
    return PostJournalHandler(uow_factory())


def _version(engine, reference) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text("SELECT version FROM ledger_accounts WHERE reference = :reference"),
                {"reference": str(reference)},
            ).scalar_one()
        )


class TestWhatACommitWrites:
    def test_a_posting_writes_journal_balances_and_operation_together(self, uow_factory, engine):
        world = open_world(uow_factory)

        result = _handler(uow_factory).handle(
            PostJournalCommand(operation(), transfer_lines())
        )

        assert result.verdict is PostingVerdict.POSTED
        assert balance(engine, ALICE) == 875
        assert balance(engine, BOB) == 100
        assert balance(engine, FEE) == 25
        assert balance(engine, CASH) == 1_000  # the bank's cash did not move: in-bank transfer
        assert count(engine, "journal_entries") == world.entries + 1
        assert count(engine, "journal_lines") == world.lines + 3
        with engine.connect() as connection:
            lines = connection.execute(
                text(
                    "SELECT line_no, account_reference, direction, amount"
                    " FROM journal_lines WHERE entry_id = :entry ORDER BY line_no"
                ),
                {"entry": result.journal_entry_id},
            ).all()
            recorded = connection.execute(
                text(
                    "SELECT journal_entry_id, rejection_reason FROM posting_operations"
                    " WHERE operation_id = :operation"
                ),
                {"operation": str(result.operation_id)},
            ).one()
        assert lines == [
            (1, str(ALICE), "DEBIT", 125),
            (2, str(BOB), "CREDIT", 100),
            (3, str(FEE), "CREDIT", 25),
        ]
        assert recorded == (result.journal_entry_id, None)

    def test_rows_read_back_rebuild_the_domain_objects(self, uow_factory):
        open_world(uow_factory)
        result = _handler(uow_factory).handle(
            PostJournalCommand(operation(), transfer_lines())
        )

        with uow_factory() as uow:
            entry = uow.journal.get(result.journal_entry_id)
            assert entry.lines == transfer_lines()
            assert uow.journal.find_by_operation(result.operation_id) == entry
            recorded = uow.operations.get(result.operation_id)
            assert recorded.is_posted
            assert recorded.journal_entry_id == entry.entry_id
            alice = uow.accounts.get(ALICE)
            assert alice.balance == irr(875)
            assert alice.control_code == "2100"
            assert alice.normal_balance is Direction.CREDIT

    def test_a_replay_is_answered_from_the_database(self, uow_factory, engine):
        world = open_world(uow_factory)
        command = PostJournalCommand(operation(), transfer_lines())
        first = _handler(uow_factory).handle(command)

        # A brand-new unit of work: the only thing it can know is what was committed.
        second = _handler(uow_factory).handle(command)

        assert second.verdict is PostingVerdict.DUPLICATE
        assert second.journal_entry_id == first.journal_entry_id
        assert balance(engine, ALICE) == 875
        assert count(engine, "journal_entries") == world.entries + 1


class TestWhatARefusalWrites:
    def test_a_rejected_posting_persists_only_its_operation_record(self, uow_factory, engine):
        world = open_world(uow_factory)
        command = PostJournalCommand(operation(), transfer_lines(amount=10_000))

        result = _handler(uow_factory).handle(command)

        assert result.verdict is PostingVerdict.INSUFFICIENT_FUNDS
        assert count(engine, "journal_entries") == world.entries
        assert count(engine, "journal_lines") == world.lines
        assert balance(engine, ALICE) == 1_000
        replay = _handler(uow_factory).handle(command)
        assert replay.verdict is PostingVerdict.INSUFFICIENT_FUNDS
        assert replay.replayed is True


class TestWhatNoCommitWrites:
    def test_a_posting_is_invisible_until_it_commits(self, uow_factory, engine):
        """Journal and balances become visible together, at commit and not before."""
        world = open_world(uow_factory)
        entry = JournalEntry.post(operation(), transfer_lines())

        with uow_factory() as uow:
            locked = uow.accounts.get_locked({ALICE, BOB, FEE})
            for account in apply_entry(entry, locked.values()).accounts:
                uow.accounts.save(account)
            uow.journal.add(entry)
            uow.flush()  # the SQL has run; the transaction is still open

            # Read through OTHER connections: nothing of this posting exists yet.
            assert balance(engine, ALICE) == 1_000
            assert balance(engine, BOB) == 0
            assert count(engine, "journal_entries") == world.entries
            uow.commit()

        assert balance(engine, ALICE) == 875
        assert balance(engine, BOB) == 100
        assert count(engine, "journal_entries") == world.entries + 1

    def test_a_rollback_leaves_nothing_behind(self, uow_factory, engine):
        entry = JournalEntry.post(operation(), transfer_lines())
        with uow_factory() as uow:
            for account in unfunded(ALICE, BOB, FEE):
                uow.accounts.add(account)
            uow.journal.add(entry)
            uow.operations.add(
                PostingOperation.rejected(
                    entry.operation_id,
                    RequestFingerprint.of(entry.lines),
                    RejectionReason.ACCOUNT_INELIGIBLE,
                    "staged only",
                )
            )
            uow.flush()
            uow.rollback()

        assert count(engine, "ledger_accounts") == 0
        assert count(engine, "journal_entries") == 0
        assert count(engine, "journal_lines") == 0
        assert count(engine, "posting_operations") == 0

    def test_an_error_inside_the_block_leaves_nothing_behind(self, uow_factory, engine):
        with pytest.raises(RuntimeError, match="boom"), uow_factory() as uow:
            for account in unfunded(ALICE, BOB, FEE):
                uow.accounts.add(account)
            uow.journal.add(JournalEntry.post(operation(), transfer_lines()))
            raise RuntimeError("boom")

        assert count(engine, "ledger_accounts") == 0
        assert count(engine, "journal_entries") == 0


class TestTheRace:
    def test_the_loser_of_a_posted_race_is_stopped(self, uow_factory, engine):
        world = open_world(uow_factory)
        operation_id = operation()
        fingerprint = RequestFingerprint.of(transfer_lines())

        # The winner: another transaction records the operation first.
        winners_entry = JournalEntry.post(operation_id, transfer_lines())
        with uow_factory() as winner:
            winner.journal.add(winners_entry)
            winner.operations.add(
                PostingOperation.posted(operation_id, fingerprint, winners_entry.entry_id)
            )
            winner.commit()

        # The loser: staged the whole posting (its own entry, same operation
        # id) and commits last.
        losers_entry = JournalEntry.post(operation_id, transfer_lines())
        assert losers_entry.entry_id != winners_entry.entry_id
        with uow_factory() as loser:
            locked = loser.accounts.get_locked({ALICE, BOB, FEE})
            for account in apply_entry(losers_entry, locked.values()).accounts:
                loser.accounts.save(account)
            loser.journal.add(losers_entry)
            loser.operations.add(
                PostingOperation.posted(operation_id, fingerprint, losers_entry.entry_id)
            )
            with pytest.raises(OperationAlreadyRecordedError):
                loser.commit()

        assert count(engine, "journal_entries") == world.entries + 1
        assert balance(engine, ALICE) == 1_000  # the loser's update rolled back

    def test_the_loser_of_a_rejected_race_is_stopped(self, uow_factory, engine):
        world = open_world(uow_factory)
        operation_id = operation()
        fingerprint = RequestFingerprint.of(transfer_lines())
        entry = JournalEntry.post(operation_id, transfer_lines())
        with uow_factory() as winner:
            winner.journal.add(entry)
            winner.operations.add(
                PostingOperation.posted(operation_id, fingerprint, entry.entry_id)
            )
            winner.commit()

        with uow_factory() as loser:
            loser.operations.add(
                PostingOperation.rejected(
                    operation_id, fingerprint, RejectionReason.ACCOUNT_INELIGIBLE, "late"
                )
            )
            with pytest.raises(OperationAlreadyRecordedError):
                loser.commit()

        assert count(engine, "posting_operations") == world.entries + 1


class TestAccounts:
    def test_saving_a_loaded_account_is_an_optimistic_update(self, uow_factory, engine):
        open_world(uow_factory)
        before = _version(engine, ALICE)

        with uow_factory() as uow:
            alice = uow.accounts.get_locked({ALICE})[ALICE]
            uow.accounts.save(blocked(alice))
            uow.commit()

        with engine.connect() as connection:
            row = connection.execute(
                text("SELECT status, version FROM ledger_accounts WHERE reference = :reference"),
                {"reference": str(ALICE)},
            ).one()
        assert row == ("BLOCKED", before + 1)

    def test_get_locked_returns_only_what_exists(self, uow_factory):
        open_world(uow_factory)

        with uow_factory() as uow:
            locked = uow.accounts.get_locked({ALICE, BOB})

        assert set(locked) == {ALICE, BOB}

    def test_an_account_this_unit_of_work_did_not_load_cannot_be_saved(self, uow_factory):
        open_world(uow_factory)

        # The row exists, but THIS unit of work never read it: saving would
        # mean writing a state whose basis this transaction never saw.
        stranger = unfunded(ALICE)[0]
        with uow_factory() as uow, pytest.raises(ValueError, match="not loaded"):
            uow.accounts.save(stranger)

    def test_the_unit_of_work_refuses_to_be_used_outside_its_block(self, uow_factory):
        uow = uow_factory()

        with pytest.raises(RuntimeError, match="not open"):
            uow.commit()


class TestStaleWrites:
    def test_a_write_based_on_an_out_of_date_read_is_refused(self, uow_factory, engine):
        """Without a lock, the version column is what stands between a stale
        read and a lost update."""
        open_world(uow_factory)

        with uow_factory() as stale:  # read WITHOUT a lock
            alice = stale.accounts.get(ALICE)
            with uow_factory() as other:  # a posting moves the balance meanwhile
                locked = other.accounts.get_locked({ALICE})[ALICE]
                other.accounts.save(
                    locked.apply_lines((line(ALICE, Direction.DEBIT, 100),))
                )
                other.commit()
            stale.accounts.save(
                alice.apply_lines((line(ALICE, Direction.CREDIT, 500),))
            )
            with pytest.raises(ConcurrentUpdateError):
                stale.commit()

        assert balance(engine, ALICE) == 900  # the stale 1,500 never overwrote it
