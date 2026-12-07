"""The consumer side of ``account.events.v1``: the ledger follows Account Service.

Account Service owns the bank accounts and their lifecycle; the ledger
keeps the financial account behind each of them. Two events drive that:

- ``account.opened`` ``{account_id, customer_id, account_number}``. The
  ledger provisions the account, filed under its number and born
  PENDING_ACTIVATION as Account Service opened it, and announces
  ``ledger.account.provisioned``. An opening the ledger cannot act on (a
  number that cannot be an account reference) is reported as
  ``ledger.account.provisioning_failed`` and not retried: the same report
  would fail the same way again.
- ``account.status.changed`` ``{account_id, previous_status, new_status,
  reason?, actor?}``. The account's status becomes the new one, as far as
  the ledger's own rules allow — a close with funds still in it makes the
  account CLOSING, and that is announced.

What makes this safe under Kafka's at-least-once delivery, and under the
reordering a producer's retry can cause:

- A redelivered event has no effect twice: its id is remembered in the
  inbox, in the same transaction as its effect.
- An event older than the change the account already carries is ignored
  (``LedgerAccount.status_changed``).
- A status event that arrives before the account's opening names an
  account the ledger does not have, and carries no number to file it
  under. It waits in ``deferred_account_events`` and is applied, in the
  order it happened, when the opening arrives.

Every event is one transaction: its effect, its inbox row and whatever
the ledger announces are committed together or not at all. A failure the
ledger does not expect (the database is down) therefore brings the whole
event back with the next delivery; nothing half of it survives.

Event versions. The envelope's ``schema_version`` is the version of the
event's contract, and the versions the ledger speaks are one table,
``AccountLifecycleHandler.SUPPORTED``: an event type and a version, and
what applies it. A producer is never upgraded at the same instant as its
consumers, so two versions of one event are on the topic for a while, and
a ledger that speaks both applies either. A version it does not speak is
refused as it is (``UnsupportedEventVersionError``) and never guessed at:
the message is dead-lettered, and a replay applies it once a ledger that
speaks the version is running. An event of a type the ledger does not act
on is ignored, whatever its version.

Whatever its version, a status change that has to wait for its account is
kept in the terms the ledger applies it in later (``account_id`` and
``new_status``): what a version means is settled when the event arrives,
not when it is applied.
"""

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import ClassVar, Self
from uuid import UUID

from app.application.ledger.events.envelope import (
    SCHEMA_VERSION,
    Event,
    parse_event,
    text_field,
    uuid_field,
)
from app.application.ledger.events.ledger_events import (
    record_account_closing,
    record_account_provisioned,
    record_provisioning_failed,
)
from app.application.ledger.exceptions import (
    ConflictingAccountEventError,
    MalformedEventError,
    UnsupportedEventVersionError,
)
from app.application.ledger.ports import UnitOfWork
from app.domain.ledger import (
    BANK_ACCOUNT_STATUSES,
    AccountReference,
    InvalidAccountTransitionError,
    JournalError,
    LedgerAccount,
    LedgerAccountStatus,
    StaleAccountStatusError,
    default_chart,
)

logger = logging.getLogger(__name__)

#: The two event types Account Service publishes about an account (CONTRACT-C).
ACCOUNT_OPENED = "account.opened"
ACCOUNT_STATUS_CHANGED = "account.status.changed"

#: Inbox identity of this handler.
HANDLER_NAME = "ledger.account-lifecycle"

_KNOWN_STATUSES = {status.value: status for status in BANK_ACCOUNT_STATUSES}


class AccountLifecycleHandler:
    """Applies one ``account.events.v1`` message to the ledger's accounts."""

    handler_name = HANDLER_NAME

    def __init__(self, uow_factory: Callable[[], UnitOfWork]) -> None:
        self._uow_factory = uow_factory

    def handle(self, message: object) -> None:
        """Process one message; a redelivery of a processed event has no effect."""
        event = parse_event(message)
        apply = self.SUPPORTED.get((event.event_type, event.schema_version))
        if apply is None:
            spoken = self._versions_spoken(event.event_type)
            if spoken:
                # An event the ledger follows, in a version it does not speak.
                raise UnsupportedEventVersionError(
                    event.event_type, event.schema_version, spoken
                )
            self._remember(event.event_id, note=f"ignored event_type {event.event_type!r}")
            return
        apply(self, event)

    def _versions_spoken(self, event_type: str) -> list[int]:
        return sorted(
            version for followed, version in self.SUPPORTED if followed == event_type
        )

    # -- account.opened, version 1 -------------------------------------------

    def _account_opened(self, event: Event) -> None:
        bank_account_id = uuid_field(event.payload, "account_id")
        account_number = text_field(event.payload, "account_number")
        with self._uow_factory() as uow:
            if not uow.inbox.record(
                event.event_id, handler_name=HANDLER_NAME, note=f"opened as {account_number}"
            ):
                return  # a redelivery: provisioned the first time
            try:
                account = LedgerAccount.provision(
                    AccountReference(account_number),
                    default_chart(),
                    bank_account_id=bank_account_id,
                    status=LedgerAccountStatus.PENDING_ACTIVATION,
                    status_changed_at=event.occurred_at,
                )
            except (ValueError, JournalError) as error:
                # Reported, never retried: the ledger does not keep an event it
                # will never be able to act on.
                record_provisioning_failed(
                    uow.events,
                    bank_account_id=bank_account_id,
                    account_number=account_number,
                    reason=str(error),
                )
                uow.commit()
                logger.error(
                    "an account cannot be opened in the ledger; the failure is reported",
                    extra={"event_id": str(event.event_id), "bank_account_id": str(bank_account_id)},
                    exc_info=error,
                )
                return
            if self._already_filed(uow, account):
                uow.commit()  # the opening was reported again under a new id
                return
            # Status events that arrived before this opening, in the order they happened.
            for waiting in uow.deferred.waiting_for(bank_account_id):
                account, note = _apply_status(
                    uow, account, waiting.payload, occurred_at=waiting.occurred_at
                )
                uow.deferred.mark_applied(waiting.event_id, note=note)
            uow.accounts.add(account)
            record_account_provisioned(uow.events, account)
            uow.commit()
        logger.info(
            "a ledger account was provisioned",
            extra={
                "account_reference": str(account.reference),
                "bank_account_id": str(bank_account_id),
                "status": account.status.value,
            },
        )

    @staticmethod
    def _already_filed(uow: UnitOfWork, account: LedgerAccount) -> bool:
        """Is the bank account filed already — exactly as this opening says?

        The same opening reported twice under two ids is harmless. Anything
        else is a contradiction the ledger must not guess its way out of: a
        bank account filed under another number, or a number already filed
        for another bank account.
        """
        filed_as = uow.accounts.reference_of_bank_account(account.bank_account_id)
        under_number = uow.accounts.get(account.reference)
        if filed_as is None and under_number is None:
            return False
        if (
            filed_as == account.reference
            and under_number is not None
            and under_number.bank_account_id == account.bank_account_id
        ):
            return True
        raise ConflictingAccountEventError(
            f"account.opened for bank account {account.bank_account_id} as"
            f" {str(account.reference)!r} contradicts the ledger, where that account is"
            f" filed as {str(filed_as)!r} and that number belongs to bank account"
            f" {under_number.bank_account_id if under_number is not None else None}"
        )

    # -- account.status.changed, version 1 -----------------------------------

    def _account_status_changed(self, event: Event) -> None:
        bank_account_id = uuid_field(event.payload, "account_id")
        reported = _status_field(event.payload)
        with self._uow_factory() as uow:
            if not uow.inbox.record(
                event.event_id,
                handler_name=HANDLER_NAME,
                note=f"reported {reported.value}",
            ):
                return  # a redelivery: applied the first time
            reference = uow.accounts.reference_of_bank_account(bank_account_id)
            if reference is None:
                # No account yet, and no number in this event to file one under.
                uow.deferred.add(
                    event.event_id,
                    account_id=bank_account_id,
                    occurred_at=event.occurred_at,
                    payload=dict(event.payload),
                )
                uow.commit()
                logger.info(
                    "a status was reported for an account the ledger does not hold yet; the report"
                    " waits for its opening",
                    extra={"bank_account_id": str(bank_account_id), "reported_status": reported.value},
                )
                return
            account = uow.accounts.get_locked({reference})[reference]
            updated, note = _apply_status(uow, account, event.payload, occurred_at=event.occurred_at)
            if updated is not account:
                uow.accounts.save(updated)
            uow.commit()
        logger.info(
            "an account's status report was applied",
            extra={"account_reference": str(reference), "note": note},
        )

    # -- anything else --------------------------------------------------------

    def _remember(self, event_id: UUID, *, note: str) -> None:
        """An event of a type the ledger does not act on: remembered so it is not read twice."""
        with self._uow_factory() as uow:
            uow.inbox.record(event_id, handler_name=HANDLER_NAME, note=note)
            uow.commit()

    #: The event versions the ledger speaks: (event type, ``schema_version``)
    #: and what applies such an event to this handler. A new version of an
    #: event is written beside the others and put here — nothing else changes.
    SUPPORTED: ClassVar[dict[tuple[str, int], Callable[[Self, Event], None]]] = {
        (ACCOUNT_OPENED, SCHEMA_VERSION): _account_opened,
        (ACCOUNT_STATUS_CHANGED, SCHEMA_VERSION): _account_status_changed,
    }


def _status_field(payload: Mapping[str, object]) -> LedgerAccountStatus:
    """The status Account Service reports; one the ledger knows, or not an event it can apply."""
    value = payload.get("new_status")
    if not isinstance(value, str) or value not in _KNOWN_STATUSES:
        raise MalformedEventError(
            f"payload field 'new_status' is not a status Account Service has: {value!r}"
        )
    return _KNOWN_STATUSES[value]


def _apply_status(
    uow: UnitOfWork,
    account: LedgerAccount,
    payload: Mapping[str, object],
    *,
    occurred_at: datetime,
) -> tuple[LedgerAccount, str]:
    """The account once one status report is applied to it, and what was done.

    Nothing changes when the report is stale (older than the change the
    account already carries) or when the account is already closed: the
    ledger follows Account Service's latest word, never an older one.
    """
    reported = _status_field(payload)
    try:
        updated = account.status_changed(reported, changed_at=occurred_at)
    except StaleAccountStatusError:
        return account, "a report dated before the change it already carries was ignored"
    except InvalidAccountTransitionError:
        return account, f"a change to {reported.value} was ignored: it is already {account.status.value}"
    if updated.status is LedgerAccountStatus.CLOSING:
        # The bank account is closed there; its funds are still here.
        record_account_closing(uow.events, updated)
        # What the account still holds is in the ledger, not in the log.
        logger.warning(
            "an account was closed at Account Service with funds still in the ledger;"
            " the money may now only go out",
            extra={
                "account_reference": str(account.reference),
                "bank_account_id": str(account.bank_account_id),
                "currency": updated.currency.value,
            },
        )
        return updated, f"{account.status.value} -> CLOSING"
    return updated, f"{account.status.value} -> {updated.status.value}"
