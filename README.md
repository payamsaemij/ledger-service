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

Run it: [Deployment](#deployment) · [Configuration](#configuration).
Call it: [API](#api) · [Security](#security) · the
[contracts](#contracts). Look after it: [Monitoring](#monitoring) ·
[Logging](#logging) · [Operating the service](#operating-the-service).

## Local development

```bash
cp .env.example .env      # fill LEDGER_DB_PASSWORD + SERVICE_TOKENS
uv sync
uv run alembic upgrade head
uv run pytest
uv run uvicorn app.main:app --port 8004 --no-access-log
```

`--no-access-log` is how the service is deployed; the service is the same
without it, for it turns the server's access log off itself and writes the
line of each request, with its request id ([Logging](#logging)).

## Deployment

One image, built from the repository's root and run on the host network, as
every service of the platform is (ADR-018):

```bash
docker compose build
docker compose run --rm --no-deps app alembic upgrade head   # once, and after every migration
docker compose up -d                                        # 127.0.0.1:8004
curl -s http://127.0.0.1:8004/health/ready
```

With the whole platform it is run from `banking-infra`, whose
`compose.stack.yaml` starts the ledger beside the other services on
`127.0.0.1:8004` (that repository's README, *System Stack*).

What the image is:

- **Small and fixed.** A multi-stage build on `python:3.14-slim` with every
  dependency locked in `uv.lock`: the application, its migrations, and
  nothing else — no tests, no `.env`, no documentation (`.dockerignore`).
- **Run by a user that can log in nowhere.** `app`, a system user with no
  password and no shell, whose code is root's and read-only to it.
- **Checked from inside.** `HEALTHCHECK` asks `/health/live` every 30
  seconds: liveness, never readiness. An instance whose database is away is
  not to be restarted; it is to be left alone until the database is back.
- **Stopped gently.** On `SIGTERM`, requests in flight get 20 seconds, then
  the event workers finish what they hold. `compose.yaml` gives the stop 45
  (`stop_grace_period`): the default 10 could cut a posting, or an event's
  offset, short.

Configuration comes from the environment or a `.env` file
([Configuration](#configuration)); the secrets are in [Security](#security).
Migrations do not run at start-up: they are a step of their own, run once
per version, before that version is started.

## Health

- `GET /health/live` — liveness (process only): `200` `{"status": "alive"}`.
- `GET /health/ready` — readiness (database reachable): `200`
  `{"status": "ready", "database": "up"}`, or `503`
  `{"status": "unavailable", "database": "down"}`.

The probes are open (the container health check carries no credentials)
and are also served under `/api/v1`. Kafka is in neither: an instance whose
broker is away is ready — it answers every request, and its events wait.

## API

Internal service API: every endpoint below requires the caller's own secret
in the `X-Service-Token` header, and is open only to the services whose
scopes say so (see [Security](#security)); an unknown secret is a `401` and
a service that may not do a thing is a `403`. Amounts are integers in
Rials, times are UTC.

| Endpoint | Scope | Returns |
|---|---|---|
| `GET /api/v1/accounts/{account_reference}` | `accounts:read` | the account: control account, normal balance, balance, status (its status at Account Service, or `CLOSING`) |
| `GET /api/v1/accounts/{account_reference}/balance` | `accounts:read` | `balance`, `reserved` and `available_balance` |
| `GET /api/v1/accounts/{account_reference}/statement?limit=20&cursor=…` | `accounts:read` | one page of the statement, newest first |
| `GET /api/v1/reconciliation` | `reconciliation:read` | the ledger checked against itself: every rule, what waits, what is in transit |
| `POST /api/v1/reconciliation/rebuild` | `reconciliation:rebuild` | the balance projections rebuilt from their sources, then the ledger checked again |
| `GET /api/v1/events/dead-letters` | `events:manage` | the messages the consumer gave up on, oldest first |
| `POST /api/v1/events/dead-letters/replay` | `events:manage` | `{replayed, still_waiting}`: every dead letter handed back to its handler |
| `GET /api/v1/events/abandoned` | `events:manage` | the events the publisher set aside |
| `POST /api/v1/events/abandoned/requeue` | `events:manage` | `{requeued}`: the abandoned events back to waiting |
| `GET /api/v1/metrics` | `metrics:read` | the operational metrics, in the Prometheus text format |
| `POST /api/v1/reservations` | `reservations:write` | a new hold (`201`), or the hold a repeated `operation_id` placed (`200`) |
| `GET /api/v1/reservations/{reservation_id}` | `reservations:read` | the reservation and, if it ended, how |
| `POST /api/v1/reservations/{reservation_id}/capture` | `reservations:write` | posts a journal entry that takes the held funds |
| `POST /api/v1/reservations/{reservation_id}/release` | `reservations:write` | lifts the hold; nothing moves |
| `POST /api/v1/operations` | `transfers:write` or `loans:write`, by `type` | the outcome of posting a transfer, an external transfer, a loan disbursement or a loan repayment |
| `GET /api/v1/operations/{operation_id}` | `operations:read` | the outcome recorded under that operation id |
| `POST /api/v1/operations/{operation_id}/reverse` | `corrections:write` and the scope of the entry's kind | the outcome of undoing, in full, the entry posted under that operation |
| `POST /api/v1/operations/{operation_id}/adjust` | `corrections:write` and the scope of the entry's kind | the outcome of correcting part of that entry with a new one |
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

### Posting the bank's operations

Transfer Service and Lending Service do not send journal lines. They say
what happened — a transfer, a loan paid out, a loan paid back — under an
operation id of their own, and the ledger decides which accounts the
entry moves:

```json
{
  "operation_id": "a1b2c3:execute",
  "type": "TRANSFER",
  "source_account_reference": "901019700101123456",
  "destination_account_reference": "902019850522678907",
  "amount": 100000,
  "fee": 2500
}
```

| `type` | The entry it posts |
|---|---|
| `TRANSFER` | source −(amount + fee), destination +amount, `FEE-INCOME` +fee |
| `EXTERNAL_TRANSFER` | source −(amount + fee), `EXTERNAL-SETTLEMENT` +amount, `FEE-INCOME` +fee |
| `LOAN_DISBURSEMENT` | `LOANS` +amount, the borrower's account +amount |
| `LOAN_REPAYMENT` | the borrower's account −amount, `LOANS` +(amount − interest), `INTEREST-INCOME` +interest |

All the legs are one journal entry: they post together or not at all.
Amounts are integers in Rials (`currency` is `IRR`, the only currency the
ledger keeps); `fee` and `interest` default to 0 and `interest` may not
exceed `amount`. A leg that moves nothing is not written. A repayment can
never pay down more than the bank is owed: `LOANS` cannot go below zero, so
an overpayment is refused whole.

`CASH`, `LOANS`, `EXTERNAL-SETTLEMENT`, `FEE-INCOME` and `INTEREST-INCOME`
are the ledger's own accounts: what the bank holds, lends, owes to the
payment rails and earns. No request names one of them where a customer's
account belongs, and nothing a caller sends moves them directly — the
operations above are how they move. The service opens them itself when it
starts (several instances may start at once), so there is no endpoint and
no backfill for them. An external transfer's amount waits in
`EXTERNAL-SETTLEMENT` until the rail settles it; settling is not part of
this API yet.

**Results.** Every outcome the ledger decides is a `200` whose body says
what happened; a caller maps `result` and never parses a message or a
status code:

| `result` | Meaning |
|---|---|
| `POSTED` | the entry is posted; `journal_entry_id` names it |
| `DUPLICATE` | this operation id was recorded already; the body is that recorded outcome |
| `INSUFFICIENT_FUNDS`, `ACCOUNT_INELIGIBLE` | refused by the state of an account — what it has available, its status, or its not being provisioned; `detail` says which account and why, and nothing moved |

An operation id has exactly one outcome, recorded in the same transaction
as its entry and final from then on. A request sent again — after a lost
answer, a timeout, a restart — is answered from that record and never
posts twice. That holds for refusals too: an id that answered
`INSUFFICIENT_FUNDS` answers it forever, so another attempt is another
operation id.

`422` is for a request the ledger refuses without recording anything, so
the operation id stays unused and the corrected request may use it: an
operation that cannot be booked as described (a transfer between one
account and itself, one of the ledger's own accounts given where a
customer's belongs, more interest than a repayment pays), a malformed
request, or a recorded id sent with another request — never `409`, which
this API keeps for "already done".

**An answer that never arrived.** When the connection drops, the request
times out, or the ledger answers `5xx` — it does not know either, its
database having failed while it was working — the caller does not know
whether its operation posted. It resolves that under the same operation id,
either way:

- `GET /api/v1/operations/{operation_id}` answers `200` with the recorded
  outcome (a posted operation answers `DUPLICATE` with its entry: it was
  posted already), or `404`: nothing is recorded under the id, so nothing
  was posted;
- or the caller sends the request again, which answers exactly the same.

A `404` is a fact about now: a request of the caller's that is still on
its way is not recorded yet and may still post. So after a `404` the
caller sends the request again — safe under the same id — instead of
concluding that it never will.

For Transfer Service and Lending Service: `POSTED` and `DUPLICATE` mean
posted, the two refusals mean not posted, with a reason that is final.
Operation ids are theirs to mint (`{transfer_id}:execute`,
`{loan_id}:disburse`, `{loan_id}:repayment:{n}`); the ledger treats an id
as opaque.

Each entry remembers which operation it books (`journal_entries.kind`),
and so do its corrections; entries the ledger posts for no operation in
particular carry none. The API does not expose it yet: it is there for
reconciliation and reporting straight from the journal.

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
  not an adjustment.

Both are idempotent per the caller's `operation_id` (in the body; the
operation being corrected is in the path). A retried request answers
`DUPLICATE` with the first outcome; the same id used for another request
is refused, never answered as a duplicate. Every `200` carries a `result`
the caller maps — `POSTED`, `DUPLICATE`, `INSUFFICIENT_FUNDS` or
`ACCOUNT_INELIGIBLE` — because only an answer that reached the caller
says what happened.

The operations API keeps each status code to one meaning, because its
callers map them: `404` nothing was posted under the operation; `409` the
entry is already reversed (callers read every `409` as "already done");
`422` anything else the ledger refuses — an operation id reused for
another request, a reversal of a reversal, an entry that still has
adjustments, an adjustment that reaches an account of another entry, a
missing reason.

Who may correct what is in [Security](#security): a correction takes two
scopes, and the requester is recorded from the authentication.

Interactive documentation: `/docs`.

### When the ledger itself fails

Two answers come from the service rather than from a rule of the ledger,
and both keep the `{"detail": …}` shape:

| Status | When | What the caller knows |
|---|---|---|
| `503` | the ledger's database is not answering: a connection refused or lost, a statement or a lock past its limit, every connection of the pool taken | the request did not complete, so nothing it did has lasted: it may be sent again under the same operation id |
| `500` | anything else — a bug, a database error that is not a lost connection | the same, and nothing more: no table, no statement, no detail of the inside |

Neither says what went wrong. The request id is in the answer's
`X-Request-ID` and in the service's [log](#logging). Nothing waits forever:
the service gives up on a connection after 5 seconds, on a statement after
30 and on a lock after 10 (`app/infrastructure/db/engine.py`).

### The callers

**Transfer Service** calls the ledger through
`FINANCIAL_EXECUTION_MODE=ledger` and is given a credential with
`transfers:write`, `operations:read` and `corrections:write`. Its adapter
(`app/infrastructure/execution/http_ledger.py`, in its own repository) is
tested against the same contract files as this service, and its README has
the mapping from the answers above to what Transfer does with them.

**Lending Service** does not exist yet. When it is written, it is given
`loans:write` and `operations:read`, and what it sends is the two loan
examples of `tests/support/contracts/operations`.

Neither holds a balance of its own. After a lost answer each asks under its
operation id, as [above](#posting-the-banks-operations).

## Security

The ledger's API is called by services, never by customers. Every request
is asked four questions, in order, and each is asked only once the one
before it has been answered:

| Question | Answered from | A "no" is |
|---|---|---|
| Which service is calling? | its secret | `401` |
| May that service do this? | its scopes | `403` |
| Can the accounts take it? | their status and what they have available | `200` with `INSUFFICIENT_FUNDS` or `ACCOUNT_INELIGIBLE`: the operation's final outcome, recorded |
| Does it book? | the rules of the journal | `422`: recorded nowhere, and the operation id stays unused |

A valid secret carries a request to the second question and no further.
Possession of credentials never makes a financial operation valid: that is
decided by the state of the accounts and the rules of double entry, for
every caller alike.

### Authentication: which service is calling

Each calling service holds a secret of its own and sends it in the
`X-Service-Token` header. The secret is what names the service: a request
carrying the lending service's secret *is* the lending service, whatever
else the request says about itself.

A request with no secret, a wrong one, or one the ledger does not know is
answered `401` with one fixed message, whichever of those it was. Every
secret is compared on every request, in constant time, so neither the
answer nor the time it takes says anything about them.

The secrets are configured in `SERVICE_TOKENS`, one JSON object on a single
line: each service's name, its secret and its scopes.

```json
{
  "transfer-service": {
    "token": "<a secret of its own>",
    "scopes": ["accounts:read", "transfers:write", "reservations:write"]
  },
  "prometheus": {"token": "<another one>", "scopes": ["metrics:read"]}
}
```

The ledger refuses to start unless every secret is 32 to 128 characters of
letters, digits, `-` and `_` (`openssl rand -hex 32` gives one), no
example value is in use, no two services share a secret, and — in
production — each is at least 48 characters long. Nothing about the
secrets is ever logged, echoed, or printed with an error: a configuration
that fails says what is wrong with which service, never what the value was.

### Authorization: what the service may do

Each service holds a set of scopes and each endpoint requires exactly one —
the Scope column of the [API table](#api). A service without it is
answered `403`, naming it and the scope it lacks, and nothing is recorded
or changed:

```json
{"detail": "transfer-service may not do this: it lacks loans:write"}
```

Three rules say what the scopes mean for money:

- **Each kind of operation is its own scope.** The transfer service may
  post transfers (`transfers:write`) and the lending service may post
  loans (`loans:write`); neither can post the other's.
- **A correction takes two scopes.** Reversing or adjusting an entry needs
  `corrections:write` *and* the write scope of that entry's kind: whoever
  may undo an operation could have posted it, so only a service allowed to
  post it may take it back. An entry posted for no operation in particular
  — a funding entry — has no kind, and takes `corrections:write` alone.
- **Who asked is who was authenticated.** A correction records who asked
  for it, and the ledger takes that from the authentication, never from the
  request: the requester is the service whose secret was sent. A request
  body has no field that could say otherwise.

Reading and writing are separate scopes: `accounts:read`,
`operations:read` and `reservations:read` answer questions and change
nothing. The operational endpoints have scopes of their own, because they
act on the whole ledger at once — rebuilding projections, replaying dead
letters, re-queuing abandoned events — and they go only to an operator's
credential. The metrics have one too, so that a scraper is given nothing
else.

A service is given the smallest set of scopes that lets it do its job. The
ledger enforces the set it is given; it does not judge whether the set is
sensible, so which service gets which scope is a deployment decision, and
belongs in the review of that deployment's configuration.

### Rotating a secret

A service has exactly one secret, and no two services may share one, so a
secret is never valid twice: changing one is the same change on both
sides. Getting the order wrong loses nothing. A request with a secret the
ledger no longer knows is refused before anything is touched, and the
caller sends the same operation id again once its new secret is in place.

### What this is, and what it is not

- **Static secrets, a trusted network.** The ledger and its callers share
  a secret; nothing is signed and nothing expires. That is the platform's
  model for its own services, and it is only as safe as the network it
  runs on: the services talk plain HTTP on the host's loopback, and traffic
  between them is protected by that network — or by TLS terminated in
  front of the service — never by this service itself.
- **A file is not a vault.** `SERVICE_TOKENS` in a `.env` file is for
  development. A real deployment supplies the same variable from the
  platform's secret store.
- **Writes are accounted for; reads are not.** Every posting, every
  correction (with who asked, and why), every hold and every replay is
  recorded in tables that nothing updates or deletes. Who read a balance or
  a statement is not recorded; what each request leaves behind is one log
  line (see [Logging](#logging)).
- **No second pair of eyes.** A correction is one service's decision. A
  reversal above some amount waiting for a second service's approval is
  not built.
- **No rate limiting.** The ledger limits nothing per caller; its callers
  are services with a job to do, and limiting them is the platform
  gateway's business when there is one.
- **Nothing is encrypted here.** The database's disk and its backups are
  the infrastructure's (see `banking-infra`).
- **No compliance claim.** No jurisdiction's requirements have been
  assessed against this service.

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
- The ledger's own accounts (`CASH`, `LOANS`, `EXTERNAL-SETTLEMENT`,
  `FEE-INCOME`, `INTEREST-INCOME`) are opened by the service when it
  starts, with one insert per account that does nothing for an account
  that is there already — so instances may start at once, and no request
  ever finds one missing. Which lines a transfer, an external transfer, a
  disbursement or a repayment is made of is the ledger's rule
  (`app/domain/ledger/journal/booking`), never something a caller sends.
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

Each delivery of an event to its handler is one span, and the handling runs
inside it. The span is under the span the record's `traceparent` header
names — Account Service's publishing of the event, in the trace of the
request that caused it — or the root of a trace of its own where the record
carries none.

A status event can arrive before the account's opening — the outbox
publisher retries a failed row later, so order is not guaranteed — and it
carries no number to file an account under. Such an event waits in
`deferred_account_events` and is applied, in the order it happened, when
the opening arrives.

What the ledger does not understand it reports instead of guessing at: a
malformed envelope, a status it does not know, an opening that contradicts
what it already holds. Such an event is never retried — delivering it again
cannot help — it is dead-lettered at once (see
[Reliable delivery](#reliable-delivery)).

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
consumer. Every event leaves in version 1 of its contract.

The row also keeps the trace the event was recorded in (`trace_parent`,
written once with the event). Each attempt to publish a record is one
span, `publish ledger.events.v1`, under the span that was open when the
event was recorded, and the record leaves with that span's context in its
`traceparent` header: the service that consumes the event processes it
under the publishing, in the trace of the request that caused it. The
envelope is as the contract says, and an event recorded outside every
request keeps no trace: it is published with no span and no header.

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

### Reliable delivery

Nothing here assumes Kafka delivers a message exactly once: the broker may
deliver a message twice, and the ledger may crash anywhere. What makes that
safe is that every effect is committed together with the memory of what
caused it — the inbox row, the outbox row.

| What fails | What happens |
|---|---|
| The ledger crashes after an event's effect, before its offset was committed | the broker delivers the event again; the inbox knows it, and nothing changes twice |
| The broker takes an event but its acknowledgement is lost | the row stays unpublished and is published again — with the same `event_id`, so every consumer sees one event |
| The database is down while an event arrives | the event is delivered again, waiting longer each time, up to `EVENT_DELIVERY_ATTEMPTS` deliveries |
| The broker is down while events wait in the outbox | the publisher tries once per cycle and keeps the rows; they go out, in order, once the broker is back |
| An event's handling still fails after the last attempt | the message is **dead-lettered** |
| An event the ledger can never process | the message is dead-lettered at once, without a retry |
| An event the broker will never take | its outbox row is **abandoned** |

**Dead letters.** A dead letter is a message the consumer gave up on. It is
kept whole in `dead_letter_events` — the message as it arrived, where it
came from, what it claimed to be, and why it ended there — and only once
that row is committed does the offset of the message move on. Nothing is
lost by being skipped, nothing blocks the partition, and nothing in the
table is ever deleted or rewritten; only a replay changes a row. A message
delivered again after it was dead-lettered is recognised and not kept twice.
The count of deliveries lives in memory: a message whose handling crashes the
process instead of raising is delivered again after every restart, and never
reaches the dead letters.

Dead-lettered at once is what retrying cannot fix: a malformed envelope, a
status Account Service has and the ledger does not, an opening that
contradicts what the ledger holds, or a version of an event the ledger does
not speak. Anything else — the database is down, say — is retried first:
the wait before the second delivery is `EVENT_RETRY_BACKOFF_SECONDS`, and it
doubles with every attempt.

**Event versions.** The envelope's `schema_version` is the version of the
event's contract. The versions the ledger speaks are one table,
`AccountLifecycleHandler.SUPPORTED`: an event type and a version, and what
applies it. A producer is never upgraded at the same instant as its
consumers, so two versions of one event are on the topic for a while, and
the ledger applies every version it speaks. A version it does not speak is
refused as it is, never guessed at, and waits among the dead letters until a
ledger that speaks it replays it. An event of a type the ledger does not act
on is ignored, whatever its version. To support a new version, write what
applies it and put it in the table. The ledger's own events are all
published in version 1: a payload never changes under the version it was
published with.

**Publishing.** Events are published in the order they were written. The
publisher stops at the first row the broker did not take, so nothing
published later overtakes it — and a broker that is away costs one failed
attempt per cycle, not one per row. A row the broker will never take as it
is (a record it refuses, an envelope that cannot be built) is abandoned at
once: it stays in the outbox with `last_error` and `abandoned_at` set, is
left out of the publisher's scan, and goes out on a later cycle once it is
re-queued.

**Recovery.** Both dead ends have a way back over the API, and both are
safe to repeat — a replay never applies an event twice, and a republished
event carries the `event_id` it was minted with:

| Endpoint | Does |
|---|---|
| `GET /api/v1/events/dead-letters?limit=50` | the dead letters that still wait, oldest first, with why |
| `POST /api/v1/events/dead-letters/replay` | hands every waiting dead letter back to its handler |
| `GET /api/v1/events/abandoned` | the events the publisher set aside, with why |
| `POST /api/v1/events/abandoned/requeue` | puts them all back to waiting for the publisher |

A replay hands each kept message back to the same handler, oldest first.
Taken, the dead letter is stamped `replayed_at` and stops waiting; failed
again, it goes on waiting with `last_error`. A message whose effect landed
the first time is recognised by the inbox and changes nothing twice. What
waits is also counted by [reconciliation](#reconciliation) and exported to
the [metrics](#metrics).

## Reconciliation

Every posting proves, inside its own transaction, that its entry balances
and that the accounts can take it. That is online validation: what keeps
the ledger right as it goes. Reconciliation is the check after the fact —
the whole ledger compared with itself, table against table, read-only and
without a lock.

It runs before the service answers and then every
`RECONCILIATION_INTERVAL_SECONDS` (60 by default: each run reads the whole
journal, so a large ledger wants a longer one), and whenever an operator
asks:

| Endpoint | Returns |
|---|---|
| `GET /api/v1/reconciliation` | reconciles now: every rule, what waits, what is in transit |
| `POST /api/v1/reconciliation/rebuild` | the projections rebuilt from their sources, then the ledger reconciled again |

```json
{
  "started_at": "2026-11-29T20:41:07.412Z",
  "took_ms": 38,
  "consistent": true,
  "counts": {"accounts": 7, "journal_entries": 8, "journal_lines": 21, "…": "…"},
  "checks": [{"check": "balance_projection", "violations": 0, "examples": []}],
  "backlogs": {"outbox_pending": 0, "dead_letters_waiting": {}, "…": "…"},
  "in_transit": {"balance": 200, "transfers": 1}
}
```

`200` whatever it found: `consistent` in the body says whether a rule is
broken. Reporting changes nothing.

### What it checks

| Rule | Broken when |
|---|---|
| `balance_projection` | an account's stored `balance` is not the net of its journal lines |
| `reserved_projection` | an account's stored `reserved` is not the sum of its ACTIVE holds |
| `available_floor` | what an account has, as its lines and its holds say, is below its floor |
| `balanced_entries` | an entry's debits and credits do not add up to the same amount, or it has no lines |
| `operation_link` | an entry has no operation record, or an operation record points at another operation's entry — an operation posted twice, or not at all |
| `reservation_trace` | a hold's audit trail does not end where the hold is |
| `provisioning_announcements` | a bank account the ledger holds was not announced exactly once as `ledger.account.provisioned`, or one was announced that the ledger does not hold |
| `trial_balance` | the stored balances do not cancel out: what the ledger holds and is owed is not what it owes and has earned |

Every question it asks is one statement, so no answer mixes what was true
before a change with what was true after it. A finding names at most ten
of the records that break it.

Beside the rules the report carries what **waits** — none of it means the
books are wrong, and none of it counts against `consistent`: events still
to be published and events abandoned in the outbox, dead letters, status
events waiting for the account they name, and the money **in transit**: the
balance of `EXTERNAL-SETTLEMENT`, sent out through a payment rail and not
settled by it.

### The four kinds of reconciliation

- **Online validation** is what every posting enforces in its own
  transaction.
- **Internal reconciliation** is this: the ledger's own records against each
  other. It is the only kind the ledger can do alone, and the one this
  service implements.
- **Cross-service reconciliation** compares the ledger with another
  service's records — every transfer at Transfer Service has exactly one
  posting here. It needs those records, and it is not built: the ledger
  publishes nothing about a posting yet for another service to reconcile
  against.
- **External reconciliation** compares the money in transit with a payment
  rail's settlement reports. The rail is not integrated and nothing here
  pretends it is; the in-transit balance is reported so that, when it is,
  the day's work is a comparison and not a dig through the journal.

### When a rule is broken

- **A projection** (`balance_projection`, `reserved_projection`): rebuild
  it. `POST /api/v1/reconciliation/rebuild` rewrites only the accounts
  whose projections disagree, from the journal and the reservations — their
  sources — and answers with how the ledger stands afterwards. Where the
  sources themselves put an account below its floor it refuses (`422`):
  that is not a projection to repair.
- **Anything in the journal** (`balanced_entries`, `operation_link`): stop
  and investigate. The database refuses each of these at commit, so a
  finding means a guard was bypassed. The journal is never rewritten to
  make a finding go away; what to do is a person's decision, made on the
  evidence — and posted as a correction if money has to move.
- **An audit trail or an announcement** (`reservation_trace`,
  `provisioning_announcements`): a record was written outside its use case.
  No money moved wrongly; find how.
- **`trial_balance`** rarely stands alone: it is the sum of the others, and
  the other rules say where to look.

## Monitoring

### Metrics

`GET /api/v1/metrics` exports the operational state in the Prometheus text
format. Like every endpoint it requires a secret, because what it exports —
how much money waits in transit, what the reconciliation found — is the
bank's business. The scraper is given a credential of its own, holding
`metrics:read` and nothing else, so it can do no harm if it leaks; the
scrape sends it as the `X-Service-Token` header (a custom header in the
scraper's configuration, or a proxy in front that adds it).

| Metric | What it says |
|---|---|
| `ledger_reconciliation_violations{check}` | records breaking each rule, as the last reconciliation found them |
| `ledger_reconciliation_last_run_timestamp_seconds` | when the ledger was last reconciled |
| `ledger_reconciliation_last_run_duration_seconds` | how long that took |
| `ledger_reconciliation_failed_runs_total` | reconciliations this process could not finish |
| `ledger_outbox_events_pending` | events the ledger recorded and the broker has not taken |
| `ledger_outbox_events_pending_for_seconds` | how long the oldest of them has waited |
| `ledger_outbox_events_abandoned` | events set aside until an operator re-queues them |
| `ledger_outbox_events_published_after_retry_total` | events that went out after at least one failed attempt |
| `ledger_dead_letters_waiting{failure}` | messages the consumer gave up on that no replay has taken |
| `ledger_dead_letters_waiting_for_seconds` | how long the oldest of them has waited |
| `ledger_dead_letters_replayed_total` | dead letters a replay took |
| `ledger_deferred_account_events_waiting` | status events waiting for the account they name |
| `ledger_deferred_account_events_waiting_for_seconds` | how long the oldest of them has waited |
| `ledger_kafka_consumer_lag` | messages on its topic that the consumer's group has not committed past |
| `ledger_kafka_consumer_lag_timestamp_seconds` | when that was measured |
| `ledger_in_transit_balance` | Rials sent out through a payment rail and not settled |
| `ledger_external_transfers_posted` | external transfers posted; nothing in the ledger settles them |
| `ledger_accounts`, `ledger_journal_entries` | the size of the ledger |
| `ledger_db_pool_connections{state}` | database connections: `idle` or `checked_out` |

Nothing is computed for a scrape. The numbers are the last
reconciliation's (at most one interval old), the consumer's last lag
measurement, and the pool as it stands — so the endpoint answers while the
database is down, which is when it matters. A metric that depends on the
report is absent until a reconciliation has completed in the process, never
exported as zero.

Beside it, `GET /metrics` answers what every service of the platform answers:
the technical metrics of the platform's metrics standard
(`banking-observability`, `docs/standards/metrics.md`) — requests, statements,
the pool, the garbage collector, the event loop, the process and what Kafka
answered — and one metric of the ledger's own, which the same standard lets
it count:

| Metric | What it says |
|---|---|
| `ledger_posting_operations_total{outcome}` | operations the ledger answered: `POSTED`, `INSUFFICIENT_FUNDS`, `ACCOUNT_INELIGIBLE` or `DUPLICATE` |

It is told as each answer is final — the outcome committed, or read from the
record of an earlier request — so it is a moment old at most, and there from
the first scrape, at zero. A request sent again under a recorded operation id
is one `DUPLICATE`, never a second posting or a second refusal. A request
refused before anything is recorded (a `4xx`) counts for nothing here: the
HTTP metric has it. The two refusals are outcomes and not errors — an error
rate is `5xx` answers and `db_errors_total`, never them.

What the ledger did with Kafka is on the same answer, for its two topics and
by the same standard (its section *Kafka: sends and deliveries*):

| Metric | What it says |
|---|---|
| `kafka_producer_messages_total{topic, outcome}` | every event the outbox sent to `ledger.events.v1`: `sent` when the broker acknowledged it, `failed` when it did not and the row waits for a later cycle |
| `kafka_consumer_deliveries_total{topic, outcome}` | every delivery of a message of `account.events.v1` to its handler: `handled`; `retried`, the handler raised and the message is delivered again; `dropped`, it raised on the last delivery allowed — which here is a message kept as a dead letter |

Each has a duration beside it, `kafka_producer_send_duration_seconds` and
`kafka_consumer_processing_duration_seconds`. A send and a delivery are
counted each time they happen, so an event delivered three times is three
deliveries. What the lag, the outbox and the dead letters hold is not here:
it is behind the token, at `/api/v1/metrics`, as before.

`/metrics` needs no token: it says how many, never who or how much. What says
how much stays behind `metrics:read`. A restart begins the count again, which
Prometheus reads as a reset. A scrape of `/metrics` is not counted as a
request, and a scrape of `/api/v1/metrics` is counted like any other.

### What to alert on

- `ledger_reconciliation_violations` above zero for any check: the books
  are wrong. `balanced_entries` and `operation_link` are the most serious —
  the database refuses them at commit — and they are for a person, not a
  rebuild.
- `time() - ledger_reconciliation_last_run_timestamp_seconds` beyond a few
  intervals, or a rising `ledger_reconciliation_failed_runs_total`: nobody
  is minding the ledger.
- `ledger_dead_letters_waiting` above zero: an account event was not
  applied. `UNPROCESSABLE` waits for a fix or an upgrade and then a
  replay; `RETRIES_EXHAUSTED` usually clears with a replay alone.
- `ledger_outbox_events_pending_for_seconds` growing: the broker is away or
  the publisher cannot publish. `ledger_outbox_events_abandoned` above zero
  means an event will not go out until it is re-queued.
- `ledger_kafka_consumer_lag` growing: the consumer is not keeping up, or
  is not running.
- `time() - ledger_kafka_consumer_lag_timestamp_seconds` beyond a few
  minutes: the consumer has not been able to measure its lag at all — there
  is no broker to measure against, or it holds no partition.
- `ledger_deferred_account_events_waiting_for_seconds` growing: a status
  event is waiting for an account whose opening never arrived.

### Health

Readiness stays what it was — the database is reachable — on purpose. A
drifted projection or a waiting dead letter does not make an instance "not
ready": taking every instance out of service over a finding would turn a
report into an outage. Findings go to the metrics, where an alert can name
the rule.

## Operating the service

### Starting, upgrading, stopping

1. **Before the first start, and after every version that carries a
   migration:** `alembic upgrade head` against the ledger's database (from
   the image: `docker compose run --rm --no-deps app alembic upgrade head`).
   The service opens its own accounts itself; it does not run migrations.
2. **Start.** On a configuration it will not run with, the service refuses
   to start and names the setting — and, for a credential, the service: a
   missing secret, an example secret, two services sharing one,
   `DEBUG=true` in production. At start it connects to the database, opens
   its own accounts, reconciles once, and starts the event workers and the
   sweeps. A broker that is away changes none of that.
3. **Stop.** `SIGTERM` (what `docker stop` and `docker compose down` send):
   requests in flight get 20 seconds, the event workers finish the message
   they hold, the connections are closed. Give the stop at least 45 seconds.
4. **Several instances.** Start as many as needed. Each opens whatever own
   account is missing and nothing more; the consumer group shares the topic
   between them; a posting is made safe by the row locks of its accounts,
   never by the instance that carries it.

### When something is wrong

| What is seen | What it means | What to do |
|---|---|---|
| `503` from every request; readiness says `database: down` | PostgreSQL is away, or every connection is taken | Nothing is lost while it is away — a refused request is recorded nowhere, and its caller sends it again under the same id. The line the readiness probe leaves says which of the two it is. Bring the database back; the service needs nothing. |
| Requests slow, then `503` | a statement or a lock is waiting past its limit | A transaction holds locks for long: look for the blocker in `pg_stat_activity`. |
| `500`, with a request id | a bug, or a database error | Find the id in the log: the request's line carries the exception and its traceback. |
| `401` from one service | its secret is not the one the ledger holds | Put the same secret on both sides ([Rotating a secret](#rotating-a-secret)). |
| `403` from one service | it is not allowed to do that | Give it the scope at the ledger — or ask why it is asking. |
| `ledger_outbox_events_pending_for_seconds` growing | the broker is away, or refuses the records | The log says which. Nothing is lost: the events go out, in order, once the broker is back. |
| `ledger_kafka_consumer_lag_timestamp_seconds` standing still | the consumer has not measured its lag for want of a broker | As above. |
| Dead letters waiting | an event could not be applied | [Reliable delivery](#reliable-delivery): fix the cause, then replay. |
| A reconciliation rule broken | the records disagree | [When a rule is broken](#when-a-rule-is-broken). |
| The service will not start | the message names the setting | Fix it. A start that cannot write its own accounts stops: the database is not writable. |

### Backup and restore

The ledger is its database: `ledger_db`, one PostgreSQL database, with no
copy of its books anywhere else (Kafka holds its announcements for seven
days, and announcements are not the books). It is backed up and restored
with the platform's other databases by `banking-infra`'s scripts. Nothing
in a restored ledger is rewritten, so a restore to an earlier moment has
lost the postings made after it — and every caller has the means to find
out: it asks under its operation ids, and sends again what is not recorded.

## Configuration

| Variable | Default | Says |
|---|---|---|
| `ENVIRONMENT` | `development` | `production` refuses `DEBUG=true` and secrets shorter than 48 characters |
| `DEBUG` | `false` | with `true`, an unhandled error returns its traceback to the caller: never outside development |
| `APP_HOST`, `APP_PORT` | `0.0.0.0`, `8000` | where the server listens inside the container; the deployment names the port |
| `LEDGER_DB_HOST`, `LEDGER_DB_PORT`, `LEDGER_DB_NAME`, `LEDGER_DB_USER`, `LEDGER_DB_PASSWORD` | `127.0.0.1`, `5432`, `ledger_db`, `ledger_user`, — | the ledger's own database (`banking-infra` provisions it) |
| `SERVICE_TOKENS` | — (required) | the calling services with their secrets and their scopes ([Security](#security)) |
| `KAFKA_BOOTSTRAP_SERVERS` | `127.0.0.1:9092` | the broker |
| `EVENTS_ENABLED` | `true` | both event workers; `false` to run without a broker |
| `OUTBOX_POLL_INTERVAL_SECONDS` | `2` | how often the outbox is published |
| `EVENT_DELIVERY_ATTEMPTS` | `6` | deliveries of a failing event before it is dead-lettered |
| `EVENT_RETRY_BACKOFF_SECONDS` | `1` | the wait before the second delivery; it doubles each time, to 30 s |
| `RECONCILIATION_ENABLED` | `true` | the periodic pass; `false` leaves the on-demand one |
| `RECONCILIATION_INTERVAL_SECONDS` | `60` | how often the ledger is reconciled |
| `RESERVATION_SWEEP_ENABLED` | `true` | the periodic sweep for lapsed holds |
| `RESERVATION_SWEEP_INTERVAL_SECONDS` | `30` | how often |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | — | where the service's spans are sent: the Collector's OTLP/HTTP endpoint, a base URL over `http` or `https`. Empty, no span is made ([Tracing](#tracing)) |

`.env.example` carries each with the same explanation as the code; a test
fails if the example names a setting that does not exist, leaves out one the
service needs, or holds a value the service refuses. Not settings, but limits of the service
(`app/infrastructure/db/engine.py`): 5 seconds for a connection, 30 for a
statement, 10 for a lock; a pool of 5 connections, and 10 more when they
are all taken.

## Logging

JSON on the standard output, one object per line, where the platform's
containers collect it — the shape every service of the platform shares (the
platform's logging standard, `banking-observability`,
`docs/standards/logging.md`):

```
{"timestamp":"2026-12-07T15:11:04.118Z","level":"info","service_name":"ledger-service","logger":"app.presentation.middleware","message":"request answered","request_id":"3f9a1c6e0b2d4f7a9e1c3b5d7f9a1c3e","method":"POST","route":"/api/v1/operations","status":200,"duration_ms":12}
```

Every line carries `timestamp` (RFC 3339, UTC), `level`, `service_name`,
`logger` and a fixed `message` — what varies is a field (`request_id`,
`route`, `status`, `duration_ms`, `exception_type`, …), never part of the
message text. The level is fixed: `info` for the service's own work and for
the server's own lines, `warning` for every library. There is no setting to
change it.

**Every request leaves one line**, once it is over:

- It names the request by its **method and its route as the service declares
  it** (`/api/v1/accounts/{account_reference}/statement`), never by the path
  as it was sent: no account number, no cursor, no operation id. No header
  and no body is in it. A request that matched no route is `unmatched`: there
  is no route to name it by, and its path is whatever the caller sent.
- It carries the **request id** the caller was given in `X-Request-ID` (the
  caller's own, when it sent a well-formed one): the id to quote, and to
  look for in the log of every service the request went through.
- A line written while a span is open carries the trace's `trace_id` and the
  span's `span_id` after it, read from OpenTelemetry's context: every line of
  a request, while the service sends its spans somewhere
  ([Tracing](#tracing)).
- A refusal is a `warning` — a caller with a wrong secret or a wrong scope
  says so on every request it makes — and a failure an `error`. The health
  probes and the scrapes of the metrics, at the root and under the API
  prefix, say nothing while they pass; one that fails is logged like any
  other request.
- A request that ends in an exception — the database away, a statement past
  its limit, a bug — leaves one `error` line, `request failed`, with the
  request id and what went wrong: `exception_type`, `exception_message` and
  `exception_stacktrace`, whether a handler of the service answered for it
  or the server did. The exception is written once: the server's own
  "Exception in ASGI application" line for it is kept back. A failed
  statement's text, its bound values and the database's detail are never in
  it: no account, amount or id is written with a failed statement.

**Background passes** — the sweep, the publisher, reconciliation — write the
first failure of a run with its traceback and then one line per cycle, so an
outage does not bury the log. Reconciliation says in a line whether the
ledger is consistent, and a message that could not be applied is written
once as a dead letter, with its deliveries and the reason. The Kafka client,
which reports every reconnect in several lines, is held to its first line and
then one every 5 seconds; and so is OpenTelemetry's exporter while the
Collector its spans are sent to is away.

An event says what was done to an account — opened, its status changed,
closed — by its reference and never with its balance.

Never written anywhere: a service secret, a database password, what a failed
statement carried. A field whose name holds a secret (`password`, `token`,
`api_key`, …) is written as `[redacted]`.

`app/infrastructure/logging.py` holds the handler and the formatter;
`tests/unit/test_logging.py` holds the service to the standard — one of its
tests reads the code under `app/` and fails on a `print`, on a message built
from values, or on a field named after the line itself — and
`tests/api/test_logging_api.py` and `tests/api/test_request_logging.py`
read what the real application writes.

## Tracing

The service makes a span for OpenTelemetry from the moment
`OTEL_EXPORTER_OTLP_ENDPOINT` says where its spans go — the Collector of the
observability stack, over OTLP/HTTP. Until then no span is made, and the
service spends nothing on one. The conventions are the platform's traces
standard: `banking-observability/docs/standards/traces.md`.

Four spans are made, all by the service itself:

- **One for each request**, open around the whole of its handling: the
  request's line is written inside it, so the line carries the trace's id
  and the span's, and Grafana joins the two. It is named by the request's
  **method and route as the service declares it** (`GET
  /api/v1/accounts/{account_reference}/balance`) and carries its status.
  The health probes and the scrapes of the metrics are not traced.
- **One for each database statement** made inside a span that is open,
  named by its verb (`SELECT`, `INSERT`, `UPDATE`, `DELETE`), under that
  span.
- **One for each message** the consumer delivers, open around the handling
  of that message and named `process account.events.v1`.
- **One for each attempt to publish a record**, from before it is sent until
  the broker acknowledged it or the attempt failed, and named
  `publish ledger.events.v1` — where the event kept a trace.

A context travels in `traceparent` alone, as W3C Trace Context writes it.
A request that comes with one is answered in the caller's trace: its span
is the child of the call that caused it. (The ledger calls no other
service over HTTP.) An event the ledger records keeps the trace it was
recorded in; each attempt to publish its record is a span under it, and
the record leaves with that span's context, which the consumer reads. A
request or a record that comes with none is in a
trace of the ledger's own. `tracestate` is neither read nor written, and
whatever a caller's header says of sampling, every span is recorded.

Never on a span: the path of a request as it was sent (no account number,
no operation id), its query, a header or a body; the text of a statement and
what it was given; the message of an exception. A failed statement, a failed
request and a failed message are spans in error, named by the **type** of
what raised.

Every span says whose it is — `service.name` is `ledger-service`, the name
it has in Compose, in Prometheus and in its log — and the version of the code.
Spans are sent in batches, every five seconds and at shutdown; a shutdown
waits for no more than two seconds for a Collector that is away.

A statement made outside every span — by the sweep, the reconciliation, the
outbox publisher — has no span: it would be a trace of its own, named by a
verb alone. A message whose record carried no context is handled in a trace
of its own, as a request that came with none is: the message's span is the
root, and the statements of its handling are under it.

`app/infrastructure/tracing.py` holds the provider, the statement's span
and what travels in a `traceparent`; `RequestTracingMiddleware` in
`app/presentation/middleware.py` holds the request's; the consumer's
delivery (`app/infrastructure/events/delivery.py`) opens the message's;
`tests/unit/test_tracing.py` and `tests/api/test_tracing_api.py` hold the
service to the standard, reading what a Collector of the test's own was
sent.

## Tests

```bash
uv run pytest                 # everything: unit, API and integration
uv run pytest tests/unit      # no infrastructure needed
uv run pytest tests/api       # the real application
```

### The layers

| Suite | Proves | Needs |
|---|---|---|
| `tests/unit/domain` | the rules of money, the journal, the account, the hold, the correction | nothing |
| `tests/unit/application` | each use case — its idempotency, its refusals — and the event handler and delivery policy, over in-memory ports | nothing |
| `tests/unit/infrastructure`, `tests/unit/presentation` | the Kafka adapters, the wire envelope, the ledger's own counters, the metrics text, the settings' fail-fast rules | nothing |
| `tests/unit/test_logging.py` | the log as the standard says: the shape of a line, the request's id on every line, what is never in it, a broker that floods, and the code under `app/` | nothing |
| `tests/integration` | what only PostgreSQL gives: constraints, triggers, row locks under real parallelism, one transaction per posting, the event tables, dead letters; and the Kafka adapters against a real broker | PostgreSQL; Kafka for one module |
| `tests/api` | every endpoint through the real application: status codes, shapes, authorization, validation, failures, the log of a request, and the published contracts | PostgreSQL |

The API and integration suites need the PostgreSQL provided by
`banking-infra`. Each creates its own scratch database (`ledger_db_test_<pid>`
and `ledger_db_test_api_<pid>`; override with `LEDGER_TEST_DB` and
`LEDGER_TEST_DB_API`), migrates it and drops it again when the run
finishes; the real `ledger_db` is never touched. The API suite runs the
real application against its scratch database with test-only credentials,
one per calling service (`tests/support/api.py`). The real-broker module
uses a topic and consumer groups of its own, and is skipped, with a clear
reason, when no broker is reachable. CI provides one, so there nothing is
skipped.

### Failures, and what each test verifies

A ledger is judged by what it does when something breaks. Each failure
below is staged by a test, and the test checks the money — the balances,
the journal, what is recorded — not the message:

| Failure staged | What the test verifies | Where |
|---|---|---|
| The answer to a posting is lost after the commit | the same operation id sent again answers `DUPLICATE` with the first entry: nothing posts twice | `test_operations_api`, `test_contract_api` |
| The same REST request twice | one entry, one operation record | `test_operations_api`, `test_operations` |
| The same Kafka message twice | the inbox knows it: one effect, one inbox row | `test_account_events`, `test_event_tables` |
| Kafka away after a financial commit | the service starts, answers and stops; the event waits in the outbox, its failed attempts counted, and is not abandoned | `test_lifespan_broker_outage`, `test_outbox_publisher` |
| The consumer crashes while handling a message | the effect is committed but the offset is not; the redelivery changes nothing twice | `test_event_tables`, `test_dead_letters` |
| The publisher fails | the row stays unpublished, in order, and everything behind it waits | `test_outbox_publisher`, `test_event_tables` |
| A database transaction rolls back | no entry, no line, no operation record is left; the operation id is still free, and the request can be sent again | `test_posting_persistence`, `test_failures_api` |
| The database goes away | readiness says so; every request answers `503` with one sentence and nothing of the database; the metrics still answer; the service recovers by itself | `test_failures_api` |
| A statement runs too long | it is cut off, the caller is told to try again, and nothing is recorded | `test_failures_api` |
| A bug inside the service | `500` with nothing of the inside; the request id in the answer and in the log | `test_failures_api` |
| Concurrent withdrawals | under real threads and real locks: no balance goes below its floor, and the same operation sent by many threads posts once | `test_concurrency`, `test_operations` |
| A reversal sent twice | one reversal | `test_reversals`, `test_corrections_api` |
| An `account.opened` that arrives after its status events | the status events wait, and are applied in order when it comes | `test_account_events`, `test_account_lifecycle` |
| A provisioning that cannot succeed | reported once as `ledger.account.provisioning_failed`, and not retried | `test_account_events` |
| A caller with a wrong secret, or without the scope | `401` or `403`; nothing is recorded or changed | `test_authorization_api` |

### Contracts

What another service is written against is written down in
`tests/support/contracts`, and nothing changes it quietly:

| File | Holds | Checked by |
|---|---|---|
| `openapi.json` | the API document, exactly as served | `test_contract_api`, on any difference |
| `operations/` | what Transfer Service and Lending Service send and what the ledger answered: one example per file, replayed against the real service | `test_contract_api` |
| `account.events.v1.json`, `ledger.events.v1.json` | the envelopes consumed and published, as JSON Schema | `test_event_contracts`, `test_contract_api` |

To change a contract, change the service and write its files again:

```bash
uv run python -m tests.support.contracts   # the API document and both schemas
```

The operation examples hold the service's real answers and are kept by
hand. Transfer-Service keeps a copy of `operations/` and tests its ledger
adapter against the same files, so the two services agree on the same
bytes. Lending Service does not exist yet; its contract is the two loan
examples.

### CI

`.github/workflows/ci.yaml` runs on every push and on every pull request:

- **lint** — `ruff check .`;
- **test** — the whole suite with a PostgreSQL 18 and a one-node Kafka as
  services: the migrations from an empty database, `alembic check` (models
  and migrations agree), the contract files rewritten and compared (an API
  changed without being published again fails here), and the Kafka adapters
  tested against the broker, never skipped;
- **docker-build** — the image built, and its code imported with settings
  from the environment.

## Migrations

```bash
uv run alembic revision -m "describe the change"
uv run alembic upgrade head
```
