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

## Local setup (filled in during Phase 0)

1. `cp .env.example .env` and fill in your keys (never commit `.env`).
2. `make up` — start PostgreSQL, Redis, and Qdrant.
3. `make test` — run the test suite.
