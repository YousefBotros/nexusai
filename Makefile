.DEFAULT_GOAL := help
.PHONY: help install up down logs ps test test-all lint fmt typecheck migrate migration seed seed-docs smoke run worker erp backup restore-drill chaos

help: ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  %-10s %s\n",$$1,$$2}'

install: ## Install dependencies and git hooks
	uv sync
	uv run pre-commit install

up: ## Start Postgres, Redis, Qdrant and wait until healthy
	docker compose up -d --wait

down: ## Stop the local stack (data volumes are kept)
	docker compose down

obs-up: ## Start Prometheus (:9090) and Grafana (:3000) for the API on :8000 (P8-04)
	docker compose --profile observability up -d prometheus grafana

obs-down: ## Stop Prometheus and Grafana (their data volumes are kept)
	docker compose --profile observability stop prometheus grafana

logs: ## Tail container logs
	docker compose logs -f

ps: ## Show container status
	docker compose ps

test: ## Run fast tests (in-memory SQLite, no Docker needed)
	uv run pytest -m "not integration"

test-all: ## Run everything incl. migration tests against the compose Postgres
	TEST_DATABASE_URL=postgresql+asyncpg://nexus:nexus@localhost:5432/nexusai_test uv run pytest

HOST ?= 127.0.0.1
run: ## Start the API with auto-reload on :8000 (HOST=0.0.0.0 lets Prometheus in Docker scrape it)
	uv run uvicorn nexusai.api.app:create_app --factory --reload --host $(HOST) --port 8000

ui: ## Start the web UI on :8200 (UI_* settings in .env; needs the API on :8000)
	uv run uvicorn apps.ui.app:create_app --factory --reload --port 8200

erp: ## Start the mock ERP on :8100 (MOCK_ERP_* settings in .env)
	uv run uvicorn apps.mock_erp.app:create_app --factory --reload --port 8100

lint: ## Lint + format check + type check
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy

fmt: ## Auto-format and fix lint issues
	uv run ruff check --fix .
	uv run ruff format .

typecheck: ## Type check only
	uv run mypy

smoke: ## Smoke-test Postgres/Redis/Qdrant and external APIs
	uv run python scripts/smoke_test.py

migrate: ## Apply database migrations (alembic upgrade head)
	uv run alembic upgrade head

migration: ## Autogenerate a migration: make migration m="add foo"
	uv run alembic revision --autogenerate -m "$(m)"

chaos: ## Chaos scenarios: Qdrant, LLM, reranker, Redis and ERP unreachable at the socket (P9-07)
	.venv/bin/pytest -q -p no:cacheprovider -m chaos

backup: ## Back up Postgres and the Qdrant collections to ./backups (P9-06; stop the worker first)
	scripts/backup.sh ./backups

restore-drill: ## Back up, restore into scratch names, verify, clean up (P9-06)
	scripts/restore_drill.sh

seed: ## Seed demo orgs/departments/users (run `make migrate` first)
	uv run python scripts/seed_demo.py

worker: ## Run Celery ingestion worker and its periodic database dispatcher
	uv run celery -A nexusai.workers.celery_app:celery_app worker --beat --pool=solo --loglevel=INFO

seed-docs: ## Load the 100 manifest-backed source documents and create ingestion jobs
	uv run python scripts/seed_documents.py
