# Changelog

All notable changes, newest first. The project follows the phases of
[docs/project-plan.md](docs/project-plan.md); each entry names the phase it closes. Deviations
from the plan are recorded in [docs/plan-amendments.md](docs/plan-amendments.md).

## [1.0.0] 2026-12-22: Phase 11, finalization

- README: a 20-second demo, screenshots of the ask → claim → approve → ERP journey, measured
  results, an architecture diagram, tech choices and local "try it" steps.
- `docs/architecture.md`: context, containers, API modules, ingestion, the RAG pipeline, the
  agent graph and claim lifecycle, security layers and deployment, as Mermaid diagrams.
- `docs/api.md`: roles and permissions, conventions, and worked examples for every flow.
- `docs/reports/cost-report.md`: provider cost per answer, agent run and document, measured on
  the demo stack.
- `docs/runbook.md`: start, release, roll back, restore, rotate secrets, replay failed work,
  and what to do for each alert.
- `docs/interview-pack.md`: a 5-minute demo script, interview answers with their sources, and
  resume bullets.
- Removed an unused parameter from the hybrid index's restore helper.

## 2026-12-22: Phase 10, deployment (prepared)

- Production images from one multi-stage Dockerfile (`api`, `worker`, `ui`, `mock-erp`):
  non-root, read-only, health checks, an allowlisted build context.
- Hardened production Compose: internal network for the stores, passwords on Redis and Qdrant,
  migrations before the API starts.
- CI: dependency audit, image scan and smoke test; a gated staging-to-production deploy;
  one-command rollback.
- Terraform for a managed cloud, tested with mocked providers. The live rollout (P10-06) is on
  hold: no billing account is available.
- ADR-0017 (Celery hosting) and ADR-0018 (hosting and cost); `docs/deployment.md`.

## 2026-12-22: Phase 9, reliability

- Timeouts, retries and circuit breakers on every provider and store; a tested degradation
  matrix.
- Scope-safe caches (ADR-0016); dead letters with replay; backups with a verified restore drill;
  chaos scenarios. See the reliability report.

## 2026-12-21: Cost controls

- Daily provider token caps shared by the API and workers; the golden-set spot-check closed.

## 2026-12-21: Phase 8, observability

- Request-correlated, redacted JSON logs; provider cost per request and per organization;
  Prometheus metrics, Grafana dashboards and alerts; optional Sentry.

## 2026-12-21: Abstention referral

- When the documents do not answer, the reply points the user to who can.

## 2026-12-21: Phase 7, evaluation and testing

- Golden set (92 questions), a calibrated LLM judge (ADR-0015), 30 agent tasks, a CI regression
  gate with a deterministic mini-corpus, coverage floors and load tests. See the evaluation and
  load reports.

## 2026-12-21: Phase 6, expense reimbursement workflow

- From a chat message to the ERP: extraction, deterministic policy rules, tiered human approval
  and idempotent submission (ADR-0014); the claim state machine; the mock ERP.
- The web UI (FastAPI, Jinja, htmx).

## 2026-12-21: Phase 5, security

- Token lifecycle with rotating refresh tokens; permissions read from Postgres; rate limits
  (ADR-0021); an append-only audit log and security events.
- Layered guardrails (ADR-0013) and a 57-attack security suite. See the security report.

## 2026-12-21: Phase 4, agents

- One LangGraph agent with validated intent routing, a planned workflow subgraph, allowlisted
  tools, approval of sensitive steps, Postgres checkpoints and conversation memory
  (ADR-0010, ADR-0011).

## 2026-12-21: Phase 3, advanced RAG

- Hybrid retrieval (dense + sparse, RRF), Jina reranking, follow-up rewriting, citations with
  verification, abstention, streaming (ADR-0007, 0008, 0009, 0020); structure-aware chunking and
  the ablation that chose the default pipeline.

## 2026-12-06: Phase 2, document ingestion

- Document identity, versions and supersession (ADR-0006); fail-closed document authorization
  in Postgres (ADR-0012); parsers for PDF, DOCX, TXT, CSV and ZIP; Celery ingestion; the
  documents API.

## 2026-12-01: Phase 1, backend foundation

- FastAPI app, async SQLAlchemy and Alembic; tenant isolation with `TenantRepository` and
  composite foreign keys (ADR-0002); JWT authentication; tests. The synthetic corpus of 100
  documents for two organizations followed on 2026-12-02.

## 2026-11-30: Phase 0, tooling

- Repository scaffold and project plan; the Compose stack, CI, smoke test, and the modular
  monolith layout (ADR-0001).
