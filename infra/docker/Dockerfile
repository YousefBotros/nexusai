# syntax=docker/dockerfile:1.7
# NexusAI images (P10-01). One Dockerfile, four targets: api, worker, ui, mock-erp.
#
#   docker build -f infra/docker/Dockerfile --target api -t nexusai-api .
#
# The build context is the repository root, filtered by the allowlist in .dockerignore: only
# the lockfile, the source, the prompts and the apps go in. Never .env, data, or the venv.

ARG PYTHON_IMAGE=python:3.11.18-slim-trixie
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.14.0

FROM ${UV_IMAGE} AS uv

# ---- build: resolve and install the locked dependencies into /app/.venv ----------------------
FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
# Dependencies first, in their own layer: a code change does not reinstall them.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY src ./src
# The project itself is installed in place (editable): prompts are found relative to the
# source tree (nexusai.llm.prompts), so the image keeps the repository layout.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# ---- runtime: the shared base of every target -------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
# The app runs from /app/.venv; the base image's own pip, setuptools and wheel are never used,
# and their vendored packages carry known CVEs (Trivy, P10-02). Removed, not patched.
RUN python -m pip uninstall --yes --quiet pip setuptools wheel \
    && groupadd --system --gid 10001 nexus \
    && useradd --system --uid 10001 --gid nexus --no-create-home --home-dir /nonexistent nexus \
    && mkdir -p /data/storage \
    && chown nexus:nexus /data/storage
WORKDIR /app
# Code and dependencies belong to root and are only readable by the service user: a compromised
# process cannot rewrite them. The upload store is the one writable path.
COPY --from=build /app/.venv /app/.venv
COPY src ./src
COPY prompts ./prompts
COPY apps ./apps
COPY alembic.ini ./
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    STORAGE_ROOT=/data/storage \
    APP_ENV=prod
USER 10001:10001

# ---- api ------------------------------------------------------------------------------------
# One process per container: instances, not workers, are the unit of scale. The PORT variable
# is Cloud Run's; proxy headers are read by the app itself (TRUSTED_PROXY_HOPS), not uvicorn.
FROM runtime AS api
ENV PORT=8000
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health/live', timeout=4)"
CMD ["sh", "-c", "exec uvicorn nexusai.api.app:create_app --factory --host 0.0.0.0 --port \"$PORT\" --no-proxy-headers --no-server-header --timeout-graceful-shutdown 20"]

# ---- worker -----------------------------------------------------------------------------------
# Celery ingestion worker. Exactly one worker in a deployment runs the periodic dispatcher:
# set WORKER_BEAT=1 on that one (ADR-0017). Beat's schedule file goes to /tmp, the code
# directory is read-only.
FROM runtime AS worker
ENV CELERY_CONCURRENCY=2
HEALTHCHECK --interval=60s --timeout=15s --start-period=30s --retries=3 \
    CMD celery -A nexusai.workers.celery_app:celery_app inspect ping -d "celery@$HOSTNAME" --timeout 10 >/dev/null
CMD ["sh", "-c", "exec celery -A nexusai.workers.celery_app:celery_app worker --loglevel=INFO --concurrency=\"$CELERY_CONCURRENCY\" ${WORKER_BEAT:+--beat --schedule=/tmp/celerybeat-schedule}"]

# ---- ui -----------------------------------------------------------------------------------------
FROM runtime AS ui
ENV PORT=8200 \
    UI_ENV=prod
EXPOSE 8200
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health/live', timeout=4)"
CMD ["sh", "-c", "exec uvicorn apps.ui.app:create_app --factory --host 0.0.0.0 --port \"$PORT\" --no-proxy-headers --no-server-header"]

# ---- mock-erp -----------------------------------------------------------------------------------
# The stand-in ERP, for demos and the smoke test only; a real deployment points ERP_BASE_URL at
# the real system and does not run this.
FROM runtime AS mock-erp
ENV PORT=8100
EXPOSE 8100
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health', timeout=4)"
CMD ["sh", "-c", "exec uvicorn apps.mock_erp.app:create_app --factory --host 0.0.0.0 --port \"$PORT\" --no-proxy-headers --no-server-header"]
