# Ledger Service

The authoritative financial record of the banking platform: double-entry
journal, ledger accounts, authoritative balances, idempotent financial
operations, corrections (reversals and adjustments) and reconciliation.

Part of the banking microservices family (`customer-service`,
`Identity-Service`, `Account-Service`, `Transfer-Service`). PostgreSQL
(`ledger_db`) and the Kafka broker are provisioned by the `banking-infra`
repository; the ledger follows Account Service's account lifecycle through
Kafka and announces its own events back.

## Stack

Python 3.14 · uv · FastAPI · SQLAlchemy 2 · Alembic · Pydantic 2 ·
Pytest · Docker

## Local development

```bash
cp .env.example .env      # fill LEDGER_DB_PASSWORD + SERVICE_TOKEN
uv sync
uv run pytest
uv run uvicorn app.main:app --port 8004
```

## Docker

```bash
docker compose up -d --build   # host network, binds 127.0.0.1:8004
curl -s http://127.0.0.1:8004/health/ready
```

## Health

- `GET /health/live` — liveness (process only)
- `GET /health/ready` — readiness (database reachable)

The probes are open (the container health check carries no credentials)
and are also served under `/api/v1`.

## API

Internal service API: every endpoint below requires the shared secret in
the `X-Service-Token` header (`SERVICE_TOKEN`); anything else is a `401`.
Amounts are integers in Rials, times are UTC.

| Endpoint | Returns |
|---|---|
| `GET /api/v1/accounts/{reference}` | the account: control account, normal balance, balance, status (its status at Account Service, or `CLOSING`) |
| `GET /api/v1/accounts/{reference}/balance` | `balance`, `reserved` and `available_balance` |
| `GET /api/v1/accounts/{reference}/statement?limit=20&cursor=…` | one page of the statement, newest first |
| `POST /api/v1/reservations` | a new hold (`201`), or the hold a repeated `operation_id` placed (`200`) |
| `GET /api/v1/reservations/{reservation_id}` | the reservation and, if it ended, how |
| `POST /api/v1/reservations/{reservation_id}/capture` | posts a journal entry that takes the held funds |
| `POST /api/v1/reservations/{reservation_id}/release` | lifts the hold; nothing moves |
| `POST /api/v1/operations/{operation_id}/reverse` | the outcome of undoing, in full, the entry posted under that operation |

The statement is paged with a cursor, not an offset: pass the page's
`next_cursor` to read further back. Every line carries `balance_after`,
the balance after its whole journal entry, and the page carries
`opening_balance` / `closing_balance` so it always adds up.
`opening_balance` is `null` when the page ends in the middle of an entry.

### Reservations (holds)

A hold keeps part of an account's balance out of reach without moving it:
`available_balance` is `balance` minus `reserved`, and a posting may only
decrease what is available. A hold ends in one of three ways:

- **Capture.** The caller sends one balanced journal entry. The reserved
  account's share of it must be a decrease of at most the held amount; the
  rest of the hold is given back. All legs (destination, fee, ...) go in
  that one entry and post together with the hold ending. A capture repeated
  for the same reservation answers `200` with the first capture's outcome.
- **Release.** The hold is lifted and nothing moves. The reason is kept.
- **Expiry.** There is no endpoint. A hold reserves its funds until a
  transaction ends it: every posting, new hold, capture or release first
  ends the lapsed holds of the account it touches, and a periodic sweep
  (`RESERVATION_SWEEP_INTERVAL_SECONDS`) covers the accounts nothing else
  touches. Asking for a lapsed hold answers `EXPIRED`.

Placing a hold is idempotent per `operation_id`. An account is never
over-committed: holds and postings on one account are serialised by the
account's row lock. Every change to a hold is written to an insert-only
history table in the same transaction.

Status codes: `404` unknown account or reservation; `409` a request
repeated with other content, or a hold that already ended; `422` a
well-formed request the ledger refuses (a reference that cannot be an
account, a cursor this service did not issue, a `limit` outside 1–100, a
hold larger than what is available, a capture entry that does not balance
or takes more than was held).

### Reversals and adjustments

A posted entry is never edited or deleted. A mistake is corrected with a
NEW entry that names the one it corrects and says why it was made and who
asked for it; the reason and the requester stay with the correcting entry
forever.

- **Reversal.** Undoes an entry in full: every line is mirrored (the same
  account and amount on the other side), so the books end up as they were
  before the entry was posted. The reversal is checked against what each
  account has available, like any posting: money that has been spent
  since cannot be taken back, and that refusal is recorded as the
  operation's final outcome. An entry is reversed at most once, a
  reversal is never itself reversed (a wrong one is corrected by posting
  the entry again), and an entry that has adjustments is reversed only
  after they are.
- **Adjustment.** Corrects part of an entry — a fee given back, a
  shortfall completed — with lines of the caller's choosing, on the
  accounts of the entry it corrects only. Anything else is a new posting,
  not an adjustment. Adjustments are posted with `PostAdjustmentHandler`
  and have no endpoint yet.

Reversing is idempotent per the caller's `operation_id` (in the body; the
operation being reversed is in the path). A retried request answers
`DUPLICATE` with the first outcome; the same id used for another entry is
refused, never answered as a duplicate. Every `200` carries a `result`
the caller maps — `POSTED`, `DUPLICATE`, `INSUFFICIENT_FUNDS` or
`ACCOUNT_INELIGIBLE` — because only an answer that reached the caller
says what happened.

The operations API keeps each status code to one meaning, because its
callers map them: `404` nothing was posted under the operation; `409` the
entry is already reversed (callers read every `409` as "already done");
`422` anything else the ledger refuses — an operation id reused for
another request, a reversal of a reversal, an entry that still has
adjustments, a missing reason or requester.

Reversals and adjustments are for authenticated internal services (the
`X-Service-Token`): each must say who asked for it (`requested_by`) and
why (`reason`). Role-based authorization is not part of this service yet.

Interactive documentation: `/docs`.

## Design notes

- Money reaches an account only through a journal entry: every account
  opens at zero, and `ledger_accounts.balance` is a projection of the
  account's journal lines.
- A posting locks its accounts (in a fixed order), then writes the journal,
  the balances and the operation record in one transaction. The entry is
  stamped with its posting time only once the locks are held, so a
  statement's order is the order the balances were really applied in.
- A statement page is one SQL statement: its lines and the balance after
  each of their entries come from a single snapshot, so a page never mixes
  state from before and after a posting.
- A hold (`Reservation`) moves no money: it only raises the account's
  `reserved`, a projection of its ACTIVE reservations, changed in the same
  transaction as the reservation and under the account's row lock. Every
  decrease of an account is checked against `balance - reserved`, so held
  money cannot be spent by anything else.
- `RebuildBalancesHandler` reports, and repairs, a `balance` that drifted
  from the journal or a `reserved` that drifted from the active
  reservations. It never changes the journal or the reservations.
- Foreign keys that a transaction satisfies with rows it creates itself are
  `DEFERRABLE`: they are checked at commit, so the order of the statements
  inside the transaction cannot decide whether it succeeds.
- A ledger account's status is its bank account's status at Account
  Service; the ledger never changes an account's fate on its own. What each
  status still allows where the money is, is the ledger's rule (see
  [What a status allows](#what-a-status-allows)).
- A correction (a reversal or an adjustment) is a row of `journal_entries`
  like any entry, so it is insert-only under the same trigger. The
  database also insists that a correction is justified, that an entry is
  reversed at most once (`reverses_entry_id` is unique) and that no entry
  corrects itself; the rule that an adjusted entry is reversed only after
  its adjustments is enforced under the account row locks.

## Account lifecycle events (Kafka)

Account Service owns the bank accounts; the ledger keeps the financial
account behind each of them. The two services talk only through Kafka, in
the platform's event shape (CONTRACT-C): at-least-once delivery over a
transactional outbox and inbox, JSON envelopes keyed by the aggregate id.
Delivery is at-least-once, so the ledger never lets an event have an
effect twice.

### Consumed — `account.events.v1` (group `ledger-service-account-events`)

| event_type | Effect |
|---|---|
| `account.opened` | the ledger provisions the account: filed under its number, born `PENDING_ACTIVATION` at zero, and announced as `ledger.account.provisioned`. An opening it cannot act on (a number that cannot be an account reference) is announced as `ledger.account.provisioning_failed` and not retried |
| `account.status.changed` | the account's status becomes `new_status`. An event older than the change the account already carries is ignored |
| any other event_type | remembered, no effect |

Every event is one transaction: its effect, its inbox row and whatever the
ledger announces are committed together or not at all.

A status event can arrive before the account's opening — the outbox
publisher retries a failed row later, so order is not guaranteed — and it
carries no number to file an account under. Such an event waits in
`deferred_account_events` and is applied, in the order it happened, when
the opening arrives.

What the ledger does not understand it reports instead of guessing at: a
malformed envelope, a status it does not know, an opening that contradicts
what it already holds. The consumer retries the message three times and
then skips it with an ERROR log line; there is no dead-letter topic yet.

### What a status allows

The account's status is its status at Account Service, carried over
unchanged, plus one of the ledger's own:

| status | money in | money out | new holds |
|---|---|---|---|
| `ACTIVE` | yes | yes | yes |
| `FROZEN` | yes | no | no |
| `PENDING_ACTIVATION`, `BLOCKED`, `CLOSED` | no | no | no |
| `CLOSING` | no | yes | no |

`CLOSING` is the ledger's own status: Account Service closed the bank
account while funds were still in the ledger. An account closes only with
nothing left in it, so money can never strand in a closed account; the
posting that empties a closing account makes it `CLOSED`. Until then money
may only go out of it, and the ledger announces `ledger.account.closing`.

### Published — `ledger.events.v1` (producer `ledger-service`)

Each event is written to the outbox in the same transaction as the change
it describes and published afterwards. Its `event_id` is minted when the
row is written, so a publish that is retried is the same event to every
consumer.

| event_type | Written when | Payload |
|---|---|---|
| `ledger.account.provisioned` | an `account.opened` was provisioned | `{account_id, account_number, control_code}` |
| `ledger.account.provisioning_failed` | an `account.opened` could not be acted on | `{account_id, account_number, reason}` |
| `ledger.account.closing` | a bank account was closed with funds still in the ledger | `{account_id, account_number, balance, currency}` |

`KAFKA_BOOTSTRAP_SERVERS` names the broker. `EVENTS_ENABLED=false` switches
both workers off (tests and CI do); `OUTBOX_POLL_INTERVAL_SECONDS` is how
often the outbox is published. A broker outage never crashes the service:
the publisher counts a failed attempt and retries, the consumer reconnects
with backoff, and events wait in the outbox or on the topic.

A consumer group that has never run starts from the beginning of what the
topic still holds (seven days), which provisions the accounts opened in
that window. Accounts opened before the ledger listened — or whose events
have expired — are not provisioned by replay: a backfill is left for the
reconciliation work.

## Tests

```bash
uv run pytest                 # everything: unit, API and integration
uv run pytest tests/unit      # pure unit tests, no infrastructure needed
```

The API and integration suites need the PostgreSQL provided by
`banking-infra`. Each creates its own scratch database (`ledger_db_test_<pid>`
and `ledger_db_test_api_<pid>`; override with `LEDGER_TEST_DB` and
`LEDGER_TEST_DB_API`), migrates it and drops it again when the run
finishes; the real `ledger_db` is never touched. The API suite runs the
real application against its scratch database with a test-only service
token. One integration module also needs the Kafka of `banking-infra`
(`KAFKA_BOOTSTRAP_SERVERS`); it is skipped, with a clear reason, when no
broker is reachable, and it uses a topic and consumer groups of its own.

## Migrations

```bash
uv run alembic revision -m "describe the change"
uv run alembic upgrade head
```
