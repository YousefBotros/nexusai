.DEFAULT_GOAL := help
.PHONY: help install up down logs ps test lint fmt typecheck migrate seed smoke

help: ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  %-10s %s\n",$$1,$$2}'

install: ## Install dependencies and git hooks
	uv sync
	uv run pre-commit install

up: ## Start Postgres, Redis, Qdrant and wait until healthy
	docker compose up -d --wait

down: ## Stop the local stack (data volumes are kept)
	docker compose down

logs: ## Tail container logs
	docker compose logs -f

ps: ## Show container status
	docker compose ps

test: ## Run unit tests
	uv run pytest -m "not integration"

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

migrate: ## Run Alembic migrations (added in Phase 1)
	@echo "No migrations yet - added in Phase 1."

seed: ## Seed demo data (added in Phase 1/2)
	@echo "No seed script yet - see scripts/seed_demo.py in a later phase."
