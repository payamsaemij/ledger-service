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

## Design notes

- Money reaches an account only through a journal entry: every account
  opens at zero, and `ledger_accounts.balance` is a projection of the
  account's journal lines.
- A posting locks its accounts (in a fixed order), then writes the journal,
  the balances and the operation record in one transaction.
- `RebuildBalancesHandler` reports, and repairs, a balance projection that
  drifted from the journal. It never changes the journal itself.

## Tests

```bash
uv run pytest                 # everything: unit, API and integration
uv run pytest tests/unit      # pure unit tests, no infrastructure needed
```

The API and integration suites need the PostgreSQL provided by
`banking-infra`. The integration suite creates its own scratch database
(`ledger_db_test`, override with `LEDGER_TEST_DB`), migrates it and drops
it again when the run finishes; the real `ledger_db` is never touched.

## Migrations

```bash
uv run alembic revision -m "describe the change"
uv run alembic upgrade head
```
