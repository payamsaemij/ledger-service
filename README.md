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
| `GET /api/v1/reconciliation` | the ledger checked against itself: every rule, what waits, what is in transit |
| `POST /api/v1/reconciliation/rebuild` | the balance projections rebuilt from their sources, then the ledger checked again |
| `GET /api/v1/events/dead-letters` | the messages the consumer gave up on, oldest first |
| `POST /api/v1/events/dead-letters/replay` | `{replayed, still_waiting}`: every dead letter handed back to its handler |
| `GET /api/v1/events/abandoned` | the events the publisher set aside |
| `POST /api/v1/events/abandoned/requeue` | `{requeued}`: the abandoned events back to waiting |
| `GET /api/v1/metrics` | the operational metrics, in the Prometheus text format |
| `POST /api/v1/reservations` | a new hold (`201`), or the hold a repeated `operation_id` placed (`200`) |
| `GET /api/v1/reservations/{reservation_id}` | the reservation and, if it ended, how |
| `POST /api/v1/reservations/{reservation_id}/capture` | posts a journal entry that takes the held funds |
| `POST /api/v1/reservations/{reservation_id}/release` | lifts the hold; nothing moves |
| `POST /api/v1/operations` | the outcome of posting a transfer, an external transfer, a loan disbursement or a loan repayment |
| `GET /api/v1/operations/{operation_id}` | the outcome recorded under that operation id |
| `POST /api/v1/operations/{operation_id}/reverse` | the outcome of undoing, in full, the entry posted under that operation |
| `POST /api/v1/operations/{operation_id}/adjust` | the outcome of correcting part of that entry with a new one |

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

**An answer that never arrived.** When the connection drops or the request
times out, the caller does not know whether its operation posted. It
resolves that under the same operation id, either way:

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
missing reason or requester.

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
format. Like every endpoint it requires the service token, because what it
exports — how many postings were refused, how much money waits in transit —
is the bank's business; the scrape has to send the `X-Service-Token`
header (a custom header in the scrape configuration, or a proxy in front
that adds it).

| Metric | What it says |
|---|---|
| `ledger_reconciliation_violations{check}` | records breaking each rule, as the last reconciliation found them |
| `ledger_reconciliation_last_run_timestamp_seconds` | when the ledger was last reconciled |
| `ledger_reconciliation_last_run_duration_seconds` | how long that took |
| `ledger_reconciliation_failed_runs_total` | reconciliations this process could not finish |
| `ledger_posting_operations_total{outcome}` | posting operations recorded: `POSTED`, `INSUFFICIENT_FUNDS` or `ACCOUNT_INELIGIBLE` |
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
- `ledger_deferred_account_events_waiting_for_seconds` growing: a status
  event is waiting for an account whose opening never arrived.

### Health

Readiness stays what it was — the database is reachable — on purpose. A
drifted projection or a waiting dead letter does not make an instance "not
ready": taking every instance out of service over a finding would turn a
report into an outage. Findings go to the metrics, where an alert can name
the rule.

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
