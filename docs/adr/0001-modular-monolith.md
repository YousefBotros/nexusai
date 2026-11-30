# ADR-0001: Modular monolith instead of microservices

- **Status:** Accepted
- **Phase:** 0
- **Date:** 2026-11-30

## Context
NexusAI has many concerns (ingestion, RAG, agents, security, evaluation, observability).
It is built and operated by one developer and must be deployable, testable, and
demoable at every phase. We need clear boundaries without distributed-systems overhead.

## Options considered
1. **Microservices per domain** — independent scaling and deploys; but network calls,
   contract versioning, per-service CI/deploy and distributed tracing add large cost
   for a solo project.
2. **Modular monolith (one package, strict layers)** — one deployable API, a separate
   Celery worker entrypoint from the same codebase; boundaries enforced by package
   layout and dependency direction; simple local dev, transactions, and tests.

## Decision
Modular monolith: a single `nexusai` package with layered modules (`api → services →
repositories`, plus `rag`, `agents`, `security`, ...). The API, Celery worker, Streamlit
UI, and mock ERP are separate processes/images, but only the mock ERP is a distinct
service. Modules talk through service interfaces, not each other's internals.

## Consequences
- Fast iteration, one CI pipeline, easy tenant-safe transactions.
- Boundaries rely on discipline; add import-linter or similar if they erode.
- Revisit if a component (e.g. ingestion workers) needs independent scaling or a
  different runtime. The worker split already makes that extraction cheap.
