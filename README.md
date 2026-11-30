# NexusAI

Enterprise intelligence and agentic workflow platform: document intelligence,
advanced RAG with citations, LangGraph agents with human approval, multi-tenant
security, evaluation, observability, and cloud deployment.

**Status:** Phase 0 (setup). See [docs/project-plan.md](docs/project-plan.md) for the full plan.

## Repository layout

- `src/nexusai/` — backend package (API, RAG, agents, workflows, security, evaluation)
- `apps/` — Streamlit UI and mock ERP service
- `tests/` — unit, integration, API, security, RAG, agent, and load tests
- `eval/` — golden datasets and evaluation reports
- `infra/` — Docker and Terraform
- `docs/` — plan, architecture, ADRs, reports

## Local setup

Prerequisites: Python 3.11+, [uv](https://docs.astral.sh/uv/), Docker with Compose v2.

1. `cp .env.example .env` and fill in your keys (never commit `.env`).
2. `make install` — install dependencies and git hooks.
3. `make up` — start PostgreSQL, Redis, and Qdrant and wait until healthy.
4. `make smoke` — verify infra and external APIs (keys left empty are skipped).
5. `make test` / `make lint` — run tests and lint/type checks.

Run `make help` for all targets. Architecture decisions live in [docs/adr/](docs/adr/).
