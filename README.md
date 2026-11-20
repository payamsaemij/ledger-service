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

## Migrations

```bash
uv run alembic revision -m "describe the change"
uv run alembic upgrade head
```
