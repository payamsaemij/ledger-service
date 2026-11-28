"""The account lifecycle through the real application: what the API reports.

The lifecycle itself arrives as Account Service's events (no endpoint
changes a status), so these tests move the account the way an event would
and read it back through the API.
"""

from app.application.ledger.commands.post_journal import PostJournalCommand, PostJournalHandler
from app.domain.ledger import Direction, LedgerAccountStatus
from tests.support.api import ACCOUNTS, AUTH
from tests.support.ledger import ALICE, BOB, line, operation, status_changed
from tests.support.world import open_world


def _reported(uow_factory, status) -> None:
    with uow_factory() as uow:
        account = uow.accounts.get_locked({ALICE})[ALICE]
        uow.accounts.save(status_changed(account, status))
        uow.commit()


def _status_of(client) -> str:
    account = client.get(f"{ACCOUNTS}/{ALICE}", headers=AUTH)
    balance = client.get(f"{ACCOUNTS}/{ALICE}/balance", headers=AUTH)
    assert account.status_code == balance.status_code == 200
    assert account.json()["status"] == balance.json()["status"]
    return account.json()["status"]


def test_the_api_reports_the_status_as_account_service_has_it(client, uow_factory) -> None:
    open_world(uow_factory)

    for status in (
        LedgerAccountStatus.PENDING_ACTIVATION,
        LedgerAccountStatus.ACTIVE,
        LedgerAccountStatus.FROZEN,
        LedgerAccountStatus.BLOCKED,
    ):
        _reported(uow_factory, status)

        assert _status_of(client) == status.value


def test_an_account_closed_with_funds_in_it_reports_closing_until_they_are_gone(
    client, uow_factory
) -> None:
    open_world(uow_factory)  # Alice holds 1,000

    _reported(uow_factory, LedgerAccountStatus.CLOSED)

    assert _status_of(client) == "CLOSING"
    PostJournalHandler(uow_factory()).handle(
        PostJournalCommand(
            operation(),
            (line(ALICE, Direction.DEBIT, 1_000), line(BOB, Direction.CREDIT, 1_000)),
        )
    )
    assert _status_of(client) == "CLOSED"
