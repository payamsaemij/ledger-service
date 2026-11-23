# Ledger Service

The authoritative financial record of the banking platform: double-entry
journal, ledger accounts, authoritative balances, idempotent financial
operations, reversals and reconciliation.

Part of the banking microservices family (`customer-service`,
`Identity-Service`, `Account-Service`, `Transfer-Service`). PostgreSQL
(`ledger_db`) is provisioned by the `banking-infra` repository.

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
| `GET /api/v1/accounts/{reference}` | the account: control account, normal balance, balance, status |
| `GET /api/v1/accounts/{reference}/balance` | `balance` and `available_balance` |
| `GET /api/v1/accounts/{reference}/statement?limit=20&cursor=…` | one page of the statement, newest first |

The statement is paged with a cursor, not an offset: pass the page's
`next_cursor` to read further back. Every line carries `balance_after`,
the balance after its whole journal entry, and the page carries
`opening_balance` / `closing_balance` so it always adds up.
`opening_balance` is `null` when the page ends in the middle of an entry.

Status codes: `404` unknown account, `422` a reference that cannot be an
account, a cursor this service did not issue, or a `limit` outside 1–100.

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
- `RebuildBalancesHandler` reports, and repairs, a balance projection that
  drifted from the journal. It never changes the journal itself.

## Tests

```bash
uv run pytest                 # everything: unit, API and integration
uv run pytest tests/unit      # pure unit tests, no infrastructure needed
```

The API and integration suites need the PostgreSQL provided by
`banking-infra`. Each creates its own scratch database (`ledger_db_test`
and `ledger_db_test_api`; override with `LEDGER_TEST_DB` and
`LEDGER_TEST_DB_API`), migrates it and drops it again when the run
finishes; the real `ledger_db` is never touched. The API suite runs the
real application against its scratch database with a test-only service
token.

## Migrations

```bash
uv run alembic revision -m "describe the change"
uv run alembic upgrade head
```
