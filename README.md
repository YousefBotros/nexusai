# NexusAI

Enterprise intelligence and agentic workflow platform: document intelligence,
advanced RAG with citations, LangGraph agents with human approval, multi-tenant
security, evaluation, observability, and cloud deployment.

**Status:** Phase 2, Tasks 1-2 (document identity, versions, supersession and access schema). See [docs/project-plan.md](docs/project-plan.md) for the full plan.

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
4. `make migrate && make seed` — create the schema and demo tenants (AcmeBank, TelcoCo).
5. `make run` — API on http://localhost:8000 (Swagger UI at `/docs`).
6. `make test` (fast, no Docker) · `make test-all` (also runs migration tests on Postgres) · `make lint`.

Demo login (dev only): `org_admin@acmebank.example.com` / `ChangeMe-Demo-1!`
(roles available: `org_admin`, `dept_admin`, `manager`, `employee`, `auditor`; same for `telcoco.example.com`).
In Swagger, use **Authorize** with the email as the username.

Run `make help` for all targets. Architecture decisions live in [docs/adr/](docs/adr/).

## Data model (Phase 2, Tasks 1-2)

- `documents` (manifest identity), `document_versions` (ingestion history), `ingestion_jobs`,
  `document_supersessions` (edges between documents), `document_acl` (explicit grants).
- Migration `0003` refuses to run if `documents` holds rows or is referenced; its downgrade restores the Phase 1 table exactly.
- Access rules: [ADR-0012](docs/adr/0012-fail-closed-document-authorization.md). Versioning: [ADR-0006](docs/adr/0006-document-identity-versions-supersession.md).
- Deviations from the master plan: [docs/plan-amendments.md](docs/plan-amendments.md).

## Documents API (Phase 2, Task 5)

| Endpoint | Who | Purpose |
|----------|-----|---------|
| `POST /api/v1/documents` | org_admin; dept_admin (own department) | Upload a new document. Returns 201, or 409 for identical active content. |
| `POST /api/v1/documents/{id}/versions` | org_admin; dept_admin (own department) | Add a version. Returns 201. |
| `GET /api/v1/documents` | org_admin (organization); dept_admin (own department) | Metadata list, paginated. |
| `GET /api/v1/documents/{id}` | same as above | Metadata and version history. Never file content. |
| `POST /api/v1/documents/{id}/classification` | org_admin only | Change access level and lifecycle. Requires a reason. Audited. |

Defaults for every upload: access `NEEDS_REVIEW`, lifecycle `UNDETERMINED`, nothing searchable.
Files are stored under `STORAGE_ROOT`. Limits are set with `MAX_UPLOAD_BYTES` and the `MAX_ZIP_*` variables.
Permissions are temporary until Phase 5 RBAC (AMD-013).

## API (Phase 1)

| Endpoint | Purpose |
|----------|---------|
| `POST /api/v1/auth/register` | Create an organization + its first `org_admin` |
| `POST /api/v1/auth/token` | OAuth2 password login → JWT (`sub`, `org_id`, `roles`) |
| `GET /api/v1/auth/me` | Current user |
| `GET /api/v1/users` | Paginated users of the caller's org (`org_admin`, `auditor`) |
| `POST /api/v1/users` | Add a user to the caller's org (`org_admin`) |
| `GET /health/live`, `GET /health/ready` | Liveness / readiness (Postgres, Redis, Qdrant) |
