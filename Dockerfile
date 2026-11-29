# ---- build stage ----
FROM python:3.14-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.12.21 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./

# ---- runtime stage ----
FROM python:3.14-slim

# A system user with no password and no shell: the service is run, never logged
# into. The code is root's, and read-only to it.
RUN groupadd --system app && useradd --system --gid app --create-home --shell /usr/sbin/nologin app

WORKDIR /app

COPY --from=builder /app /app

USER app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    APP_PORT=8000

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os,urllib.request,sys; port=os.environ.get('APP_PORT','8000'); sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{port}/health/live', timeout=3).status == 200 else 1)"

# The service writes its own request log, each line with its request id, so
# uvicorn's is switched off. On SIGTERM a request still being answered gets
# 20 seconds to finish; give the stop at least 45 (compose.yaml does).
CMD ["sh", "-c", "exec python -m uvicorn app.main:app --host 0.0.0.0 --port \"${APP_PORT:-8000}\" --no-access-log --timeout-graceful-shutdown 20"]
