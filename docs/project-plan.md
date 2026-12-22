# NexusAI — Master Project Plan

> **Purpose:** Turn the NexusAI project brief into an ordered, checkable plan covering *all* the work before any code is written.
> **Created:** 2026-11-30 · **Status:** Planning · **Owner:** Solo developer

---

## 0. How to Use This Plan

- Every phase has **Goal → Tasks → Deliverables → Exit Criteria**. A phase is *done* only when its exit criteria pass, not when the code "looks finished".
- Tasks are checkboxes (`- [ ]`). Tick them in this file or mirror them as GitHub Issues in a Project board.
- **Schedule assumption:** ~15–20 hours/week → **~24 weeks**. If you work full-time (~40 h/week), compress to **~12–14 weeks**. Everything below is expressed as "Week N" so you can scale it.
- **Golden rule:** every phase ends with software that **runs, is tested, and can be demoed**. Never move on with something half-working.

---

## 1. Strategy: How Not to Drown

This brief is large. These rules keep it finishable.

1. **Vertical slices, not layers.** Get one thin path working end-to-end (upload → ingest → ask → cited answer) early, then deepen each part.
2. **Tenant-aware from day one.** Retrofitting multi-tenancy is painful. Every table and every Qdrant payload carries `org_id` from the first migration.
3. **Auth-lite early, full security later.** Phase 1 adds basic JWT login with `org_id` in the token. Phase 5 hardens it into full RBAC/guardrails. *(This is a deliberate change from the brief's order.)*
4. **Evaluation starts in Phase 2, not Phase 7.** Build the golden dataset while you ingest documents. Every RAG change from Phase 3 onward is measured against it. Phase 7 formalizes it.
5. **Depth in one domain beats breadth.** Pick one demo domain (Section 4) and make it excellent.
6. **Mock the outside world, make the core real.** Use a mock ERP/expense API; keep retrieval, agents, security, and evaluation genuinely engineered.
7. **Write ADRs as you decide**, not at the end (Section 6). They become your interview talking points.
8. **Keep an experiment log** (`docs/experiments.md`): config → metrics table. "Hybrid + rerank improved Recall@5 from 0.71 to 0.88" is the sentence that wins interviews.
9. **Control cost.** Use Gemini's cheaper/free tiers for development, cache aggressively, run only a small eval subset in CI.

---

## 2. Scope Tiers (Decide What Is Non-Negotiable)

| Tier | Meaning | Contents |
|------|---------|----------|
| **Tier 1 — Must ship** | The defensible core. If only this exists, the project still works in interviews. | Ingestion pipeline · Hybrid RAG + rerank + citations · LangGraph agent with HITL · Reimbursement workflow · JWT + RBAC + tenant isolation · Core guardrails · Eval framework with metrics · Structured logs + Prometheus/Grafana basics · Docker + CI · Deployed on Cloud Run |
| **Tier 2 — Should ship** | What makes it "enterprise-grade". | Full OpenTelemetry tracing · Sentry · LangSmith dashboards · Circuit breakers + provider fallback · Second workflow · Locust load report · Terraform · Backup/restore drill · Prompt-injection red-team suite |
| **Tier 3 — Stretch** | Impressive if time allows. | Semantic cache · Contextual retrieval · External OAuth IdP (Google/Keycloak) · WebSockets · Multi-agent supervisor pattern · Near-duplicate detection · Postgres Row-Level Security |

If a phase falls behind, cut from Tier 3 first, then Tier 2 (see Section 12).

---

## 3. Roadmap Overview

| Phase | Name | Weeks | Main Output | Tier |
|-------|------|-------|-------------|------|
| 0 | Setup & Foundations | 1 | Repo, tooling, local stack, ADR template, demo data plan | 1 |
| 1 | Backend Foundation & Database | 2–3 | FastAPI skeleton, Postgres schema, migrations, auth-lite, CI | 1 |
| 2 | Document Ingestion & Processing | 4–5 | Async ingestion pipeline → Qdrant, status tracking, golden set v0 | 1 |
| 3 | Advanced RAG | 6–8 | Hybrid retrieval, rewriting, rerank, citations, ablation results | 1 |
| 4 | LangGraph Agent Orchestration | 9–11 | Intent routing, planning, tools, memory, HITL | 1 |
| 5 | Enterprise Auth & AI Security | 12–13 | Full RBAC, tenant isolation, guardrails, rate limiting, audit | 1 |
| 6 | Business Workflow Automation | 14–15 | Reimbursement workflow end-to-end, approvals, audit trail | 1 |
| 7 | AI Evaluation & Testing | 16–17 | Metrics suite, regression gate, security + load tests | 1–2 |
| 8 | Observability & Monitoring | 18–19 | Traces, metrics, dashboards, cost tracking, alerts | 1–2 |
| 9 | Reliability & Scalability | 20–21 | Caching, retries, breakers, fallback, DLQ, backup, chaos tests | 2 |
| 10 | Docker, CI/CD & Cloud | 22–23 | Terraform, Cloud Run deployment, rollback, smoke tests | 1–2 |
| 11 | Finalization & Interview Prep | 24 | Docs, reports, demo video, interview pack | 1 |

> Docker Compose and a basic GitHub Actions pipeline start in **Phase 0/1**. Phase 10 only adds cloud deployment, Terraform, and release automation.

---

## 4. Demo Domain & Data

Pick **one** domain and fake it convincingly.

**Recommended domain:** internal HR / finance / IT policy knowledge for a bank or telecom (fits the reimbursement example and your target employers).

**Seed data plan (synthetic, no real confidential data):**

- **2 organizations** (e.g., `AcmeBank`, `TelcoCo`) → proves tenant isolation.
- **3 departments each** (HR, Finance, IT) → proves department-level permissions.
- **5 users per org** with roles: `employee`, `manager`, `dept_admin`, `org_admin`, plus one `auditor`.
- **~30–50 documents per org** in mixed formats (PDF, DOCX, TXT, CSV): expense policy, travel policy, leave policy, IT security policy, product FAQs, org charts, expense-limit tables (CSV).
- Include **deliberate traps**: contradictory policy versions, near-duplicate files, a restricted HR document, a document containing an embedded prompt injection, a scanned-style messy PDF.

**Tasks**
- [x] Generate synthetic documents (use an LLM, then hand-edit for realism and traps).
- [x] Write `scripts/seed_demo.py` that creates orgs, departments, users, roles, and uploads documents. *(documents load with `scripts/seed_documents.py`)*
- [x] Document the demo domain in `docs/demo-domain.md`. *(lives in `data/manifests/corpus_inventory_report.md`)*

---

## 5. Target Repository Layout

```text
nexusai/
├── src/nexusai/
│   ├── core/            # config (pydantic-settings), logging, exceptions, constants
│   ├── api/
│   │   ├── v1/          # routers: auth, orgs, users, documents, chat, workflows, approvals, eval, admin
│   │   ├── deps.py      # dependency injection (db session, current user, scope)
│   │   └── middleware/  # request-id, rate limit, audit, error handling
│   ├── db/
│   │   ├── models/      # SQLAlchemy models
│   │   ├── repositories/# data-access layer (tenant-scoped base repo)
│   │   └── migrations/  # Alembic
│   ├── services/        # business logic layer
│   ├── ingestion/       # parsers, cleaners, chunkers, metadata, embedders, indexers
│   ├── rag/             # retrievers, query transforms, reranker, compression, generation, citations
│   ├── agents/          # LangGraph graphs, nodes, state, tools registry, memory
│   ├── workflows/       # workflow definitions, business rules, extractors
│   ├── security/        # authn/authz, RBAC, guardrails, PII, injection detection
│   ├── observability/   # logging, tracing, metrics, cost tracking
│   ├── evaluation/      # datasets, metrics, runners, reports
│   ├── resilience/      # retry, circuit breaker, fallback, idempotency
│   └── workers/         # Celery app and tasks
├── apps/
│   ├── ui/              # Streamlit frontend
│   └── mock_erp/        # tiny FastAPI service simulating expense/ERP API
├── tests/
│   ├── unit/  integration/  api/  security/  rag/  agents/  load/
├── eval/
│   ├── datasets/        # golden Q&A, agent tasks, attack prompts
│   └── reports/
├── infra/
│   ├── docker/          # Dockerfiles, compose files, otel/prometheus/grafana configs
│   └── terraform/
├── docs/
│   ├── architecture.md  adr/  api.md  runbook.md  experiments.md  reports/
├── scripts/             # seed_demo.py, backup, utilities
├── .github/workflows/
├── pyproject.toml  Makefile  .pre-commit-config.yaml  README.md
```

**Tooling decisions (Phase 0):** `uv` or Poetry for dependencies · `ruff` (lint + format) · `mypy` (type check) · `pre-commit` · `pytest` · `Makefile` for common commands.

---

## 6. ADR Backlog (Engineering Decision Records)

Write one short ADR (Context → Options → Decision → Consequences) per item, at the phase shown.

| # | Decision | Phase |
|---|----------|-------|
| 1 | Monolith with modular layers vs. microservices | 0 |
| 2 | Tenant isolation strategy: shared tables + `org_id` (+ optional RLS) vs. schema/DB per tenant | 1 |
| 3 | Chunking strategy (recursive vs. structure-aware) and chunk size/overlap | 2 |
| 4 | Embedding model, dimension, and model-version pinning | 2 |
| 5 | Qdrant layout: single collection with tenant payload filter vs. collection per tenant | 2 |
| 6 | Document versioning and re-index strategy (blue/green swap) | 2 |
| 7 | Hybrid search fusion method (RRF vs. weighted) | 3 |
| 8 | Reranker placement and candidate count | 3 |
| 9 | Citation format and verification approach | 3 |
| 10 | Agent graph shape: single graph with subgraphs vs. multi-agent supervisor | 4 |
| 11 | Checkpointer/persistence for agent state and HITL | 4 |
| 12 | Authorization model: RBAC + document ACL, and where it is enforced | 5 |
| 13 | Guardrail layering (what is deterministic vs. LLM-based) | 5 |
| 14 | "LLM proposes, code validates, human approves" workflow principle | 6 |
| 15 | Eval judge model choice and calibration | 7 |
| 16 | Cache key design (must be org + permission scoped) | 9 |
| 17 | Celery on Cloud Run vs. alternatives; DLQ design | 9/10 |
| 18 | Redis/Postgres/Qdrant hosting choices and cost trade-offs | 10 |

---

# PART A — PHASE-BY-PHASE EXECUTION PLAN

---

## Phase 0 — Setup & Foundations *(Week 1)*

**Goal:** A clean, reproducible workspace so later phases never fight tooling.

**Tasks**
- [x] Create GitHub repo, `README` skeleton, license, `.gitignore`, `.env.example`.
- [x] Set up Python environment (3.11/3.12), dependency manager, `ruff`, `mypy`, `pre-commit`.
- [x] Create `docker-compose.yml` with **PostgreSQL, Redis, Qdrant** (+ named volumes, healthchecks).
- [x] Create `Makefile` targets: `up`, `down`, `test`, `lint`, `migrate`, `seed`, `fmt`.
- [x] Add GitHub Actions workflow: lint + type-check + unit tests (will run almost nothing at first — that is fine).
- [x] Create GitHub Project board; convert this plan's phases into milestones and the first 2 phases into issues. *(milestones and Issues #4–#68 on GitHub; no Project board)*
- [x] Create `docs/adr/0000-template.md` and write ADR-1.
- [ ] Create API keys (Gemini/OpenAI, Jina, LangSmith) and store them only in `.env`; confirm nothing secret is committed. *(deferred: AMD-025 for LangSmith; Gemini and Jina keys in use)*
- [x] Smoke-test each external service with a 10-line script (embed one sentence with Jina; call the LLM once; write/read one Qdrant point).
- [x] Decide the demo domain and start generating seed documents (Section 4).

**Deliverables:** repo skeleton, running local stack, green CI, ADR template, smoke-test script.

**Exit criteria:** `make up && make test` works on a fresh clone; CI is green; all three infrastructure containers report healthy.

---

## Phase 1 — Backend Foundation & Database *(Weeks 2–3)*

**Goal:** A well-structured FastAPI backend with the relational schema, migrations, and basic authentication.

**Tasks**
- [x] **Config:** `pydantic-settings` with environment-based config (dev/test/prod).
- [x] **App factory:** FastAPI app, API versioning (`/api/v1`), router registration, OpenAPI tags and metadata.
- [x] **Logging:** structured JSON logging with a request ID attached to every log line.
- [x] **Error handling:** centralized exception handlers returning a consistent error schema (code, message, request_id).
- [x] **Database:** async SQLAlchemy engine/session, connection pooling configured, dependency-injected session.
- [x] **Models (v1):** organizations, departments, users, roles, user_roles, documents (metadata), conversations, messages, audit_logs (see Appendix A).
- [x] **Alembic:** initial migration; migration check in CI.
- [x] **Layers:** repository layer (with a tenant-scoped base repository that *always* filters by `org_id`) and service layer; routers stay thin.
- [x] **Auth-lite:** register/login endpoints, password hashing (argon2/bcrypt), JWT access token containing `sub`, `org_id`, `roles`; `get_current_user` dependency.
- [x] **Pagination & filtering:** reusable pagination (cursor or page/size) and filter helpers.
- [x] **Health endpoints:** `/health/live` and `/health/ready` (checks Postgres, Redis, Qdrant).
- [x] **Tests:** pytest + HTTPX async client; test DB (testcontainers or compose); fixtures for orgs/users; first API tests.
- [ ] **CI:** run tests against service containers in GitHub Actions. *(open)*

**Deliverables:** running API with Swagger docs, migrations, seeded demo users, passing tests.

**Exit criteria:** a user from Org A can register, log in, and call a protected endpoint; a repository query without `org_id` is impossible by design (test proves it); CI runs migrations + tests green.

**Interview angle:** layered architecture, dependency injection, why tenant scoping lives in the repository base class.

---

## Phase 2 — Document Ingestion & Processing *(Weeks 4–5)*

**Goal:** Reliable, asynchronous, idempotent ingestion from upload to searchable vectors.

**Pipeline stages**
```text
Upload → Store file → Create document/version/job → [Celery]
  Parse → Clean/normalize → Chunk → Extract metadata → Embed (batched) → Upsert to Qdrant → Mark ready
```

**Tasks**
- [x] **Upload API:** `POST /documents` (multipart), file type + size validation, store file via a storage abstraction (local volume now; GCS-ready later).
- [x] **Parsers:** PDF (text-based; note OCR as out of scope or Tier 3), DOCX, TXT, CSV (row/column-aware, not blindly flattened).
- [x] **Cleaning:** whitespace/encoding normalization, header/footer removal heuristics, hyphenation fixes.
- [x] **Chunking:** implement at least two strategies (recursive + structure/heading-aware); compare them with the retrieval metric once golden set v0 exists. Keep page/section/heading in chunk metadata.
- [x] **Metadata:** title, document type, department, language, page, section, effective date, version, ACL fields.
- [x] **Embeddings:** Jina client with batching, rate-limit handling, and a pinned model version in config (verify the current model name in Jina's docs).
- [x] **Qdrant:** create collection with dense vectors (+ plan sparse vector field now for Phase 3); payload indexes on `org_id`, `department_id`, `document_id`, `version`, `is_active`; deterministic point IDs (e.g., hash of `doc_id + version + chunk_idx`) so re-runs overwrite instead of duplicating.
- [x] **Versioning:** uploading a changed file creates a new version; new version is indexed first, then old version is deactivated/removed (no search gap).
- [x] **Duplicate detection:** SHA-256 content hash per org; reject/link exact duplicates.
- [x] **Incremental ingestion:** skip unchanged documents on re-upload or bulk sync.
- [x] **Deletion & re-index:** `DELETE /documents/{id}` removes vectors + metadata + file; `POST /documents/{id}/reindex`.
- [x] **Celery:** worker app, task per document, retries with exponential backoff, `acks_late`, idempotent stages.
- [x] **Status tracking:** `ingestion_jobs` table with stage, status, error, attempts, timestamps; `GET /documents/{id}/status`.
- [x] **Failure recovery:** failed jobs keep their error; manual retry endpoint; resume from the failed stage where practical.
- [x] **Golden dataset v0:** write the first **30–40 question/answer pairs** with labeled source documents/pages while you ingest. Store in `eval/datasets/golden_v0.jsonl`.
- [x] **Tests:** parser fixtures per format; chunker property tests (no empty chunks, overlap correct, metadata preserved); idempotency (run twice → same point count); failure injection (Jina down → job fails cleanly and is retryable).

**Deliverables:** ingestion pipeline, status API, seeded corpus indexed for both demo orgs, golden set v0.

**Exit criteria:** bulk-upload the demo corpus; all documents reach `ready`; killing the worker mid-ingestion and restarting it does not duplicate or lose data; re-uploading an unchanged file does nothing.

**Interview angle:** idempotency, versioning without downtime, why deterministic point IDs matter.

---

## Phase 3 — Advanced RAG *(Weeks 6–8)*

**Goal:** Accurate, grounded, cited answers — with *measured* proof that each technique helps.

**Build in this order (measure after every step, log in `docs/experiments.md`):**

1. [x] **Baseline:** dense retrieval → top-K → generation. Record Precision@K, Recall@K, MRR, NDCG on golden v0. This is your "before" number. *(`eval/reports/ablation-2026-12-21.md`, `dense` row)*
2. [x] **Sparse retrieval:** add sparse vectors (BM25-style via FastEmbed or SPLADE) to Qdrant.
3. [x] **Hybrid search:** combine dense + sparse with fusion (RRF first; try weighted); use Qdrant's query/prefetch capabilities. *(RRF built and measured, ADR-0007/0020; weighted fusion not compared)*
4. [x] **Metadata filtering:** filters by org (mandatory), department, document type, date, active version — built from a `RetrievalScope` object, never from user-supplied text.
5. [x] **Query rewriting:** conversation-aware rewrite into a standalone query (resolves "what about for managers?").
6. [x] **Multi-query retrieval:** generate 2–4 query variants, retrieve for each, fuse results.
7. [x] **Reranking:** Jina Reranker over the top 20–50 candidates → keep top 5–8. Measure latency vs. quality gain. *(ADR-0020: NDCG@10 0.662 → 0.756 for +0.6 s p95)*
8. [x] **Context compression:** trim retrieved chunks to the sentences relevant to the question; enforce a token budget.
9. [x] **Generation with citations:** structured output where each claim cites chunk IDs; **post-verify** that every cited ID exists in the retrieved set; render `[Doc title, p.X]` in responses.
10. [x] **Abstention:** if retrieval confidence is low or context lacks the answer, say so instead of guessing. Test with unanswerable questions.
11. [x] **Multi-turn:** conversation history storage, history-aware rewriting, token-budgeted history.
12. [x] **Streaming:** SSE endpoint for token streaming plus a final event carrying citations.
13. [ ] **Contextual retrieval (Tier 3):** prepend a short LLM-generated context to each chunk before embedding; measure the gain. *(deferred: AMD-025)*
14. [x] **Prompt management:** prompts live in versioned files, not inline strings.

**Ablation table to produce (this is the headline artifact):**

| Config | P@5 | R@5 | MRR | NDCG@10 | Latency p95 |
|--------|-----|-----|-----|---------|-------------|
| Dense only | | | | | |
| + Hybrid | | | | | |
| + Rewrite | | | | | |
| + Multi-query | | | | | |
| + Rerank | | | | | |
| + Compression | | | | | |

**Tests:** retrieval unit tests with a fixed mini-corpus; citation-verification tests; abstention tests; filter-scope tests (user from Org A can never retrieve Org B chunks).

**Exit criteria:** ablation table filled; chosen default config justified in an ADR; unanswerable questions return an abstention; every answer has verifiable citations.

**Interview angle:** why hybrid beats dense alone on policy/ID-heavy text, reranker trade-offs, how you verified citations.

---

## Phase 4 — LangGraph Agent Orchestration *(Weeks 9–11)*

**Goal:** An agent that decides *what kind of help is needed* and executes multi-step tasks safely.

**Graph design (see Appendix C):** `classify_intent → route → {rag_answer | plan → execute_subtasks | clarify | refuse} → validate_output → respond`.

**Tasks**
- [x] **State schema:** typed `AgentState` (messages, intent, plan, subtask results, scope, user/org, approvals, errors, retry counts).
- [x] **Intent classification:** structured output (`knowledge_question | workflow_request | chit_chat | out_of_scope | needs_clarification`) with confidence; low confidence → clarify.
- [x] **RAG as a tool/subgraph:** reuse the Phase 3 pipeline; the agent calls it only when needed.
- [x] **Tool registry:** each tool has a Pydantic input/output schema, description, required permission, and **risk level** (`read | write | sensitive`). Tools are registered centrally and discoverable by the planner.
- [x] **Initial tools:** `search_knowledge_base`, `get_policy_requirements`, `get_employee_profile`, `validate_expense` (stub), `create_reimbursement_request` (calls mock ERP), `notify_manager` (stub). *(`create_reimbursement_request` is a stub until the mock ERP in P6-01/P6-05; limits from the policy `.docx` tables, AMD-029.)*
- [x] **Planning & decomposition:** planner produces a typed plan (steps with dependencies); executor runs steps in dependency order; independent steps may run in parallel. *(Sequential by design, AMD-031.)*
- [x] **Conditional routing:** edges based on state (e.g., validation failed → ask user; sensitive tool → approval node).
- [x] **Persistence:** Postgres checkpointer so runs survive restarts and can be resumed.
- [x] **Human-in-the-loop:** use LangGraph's interrupt mechanism before sensitive tools; approval resumes the run via API.
- [x] **Memory:** short-term (thread state) + conversation summarization when history exceeds budget; long-term memory is Tier 3.
- [x] **Retry & failure handling:** per-node retry policy, tool-error → recoverable vs. fatal classification, graceful final message on failure.
- [x] **Structured outputs:** final responses validated against Pydantic schemas.
- [x] **Execution tracking:** persist `workflow_runs` and `workflow_steps` (node, input summary, output summary, status, duration, tokens).
- [x] **Agent API:** `POST /agent/runs`, `GET /agent/runs/{id}`, streaming of step events, `POST /approvals/{id}/decision`.
- [x] **Tests:** run the graph with a **fake/deterministic LLM** to test routing and state transitions; trajectory tests (expected node/tool sequence for scripted scenarios); interrupt/resume tests.

**Exit criteria:** the same endpoint correctly handles (a) a pure knowledge question, (b) a workflow request that pauses for approval, (c) an ambiguous request that triggers clarification, (d) an out-of-scope request that is refused.

**Interview angle:** why a graph instead of a free-running ReAct loop, how interrupts/checkpoints make HITL reliable.

---

## Phase 5 — Enterprise Authentication, Authorization & AI Security *(Weeks 12–13)*

**Goal:** Prove that users cannot see or do anything outside their permissions — and that malicious inputs cannot change that.

### 5A. Identity & Access
- [x] **OAuth 2.0 + JWT:** token endpoint, short-lived access tokens, refresh tokens (rotation + revocation list in Redis), secure cookie/session handling for the UI. *(Done for the API: OAuth2 password grant, 15-minute access tokens with `jti`, rotating refresh tokens with reuse detection, revocation list in Redis (P5-03, AMD-034). UI cookie handling moves to the UI phase.)*
- [ ] *(Tier 3)* Login through an external IdP (Google OIDC or Keycloak).
- [x] **RBAC:** roles → permissions matrix (see Appendix A); permission checks via a dependency/decorator (`require("documents:read")`). *(P5-02, AMD-033.)*
- [x] **Scopes:** organization → department → document ACL. A `RetrievalScope` is built **once per request from verified claims** and is the only thing allowed to construct Qdrant filters and DB queries. *(`RetrievalScope` from `resolve_scope`; ADR-0012 Phase 5 update.)*
- [x] **Document-level authorization:** ACL fields in Postgres *and* in Qdrant payloads; enforced **before retrieval** (filter), never by post-filtering generated text. *(Enforced before retrieval. ACLs live only in Postgres, not in Qdrant payloads, by design: ADR-0012.)*
- [x] **Tool authorization:** every tool call checks the caller's permission and the tool's risk level before execution. *(Per-tool `required_permission` plus risk level and approval gate.)*
- [x] **User/role management APIs** (admin only). *(`users:read` / `users:manage`.)*
- [x] **Rate limiting:** Redis sliding-window limits per user/org/endpoint; stricter on chat and upload. *(P5-04, ADR-0021.)*
- [x] **Audit trail:** append-only `audit_logs` for auth events, document access, permission changes, tool executions, approvals. *(P5-05, AMD-035; DB-level trigger deferred to Phase 9.)*
- [ ] *(Tier 3)* Postgres Row-Level Security as defense-in-depth.

### 5B. AI Guardrails (layered)
- [x] **Input layer:** length/format validation, encoding checks, prompt-injection detection (heuristics + a lightweight classifier/LLM check), PII detection (e.g., Presidio), content-safety check. *(Heuristics and regex/Luhn PII; no LLM classifier or Presidio (AMD-036, ADR-0013). No separate content-safety classifier.)*
- [x] **Retrieval layer:** treat retrieved text strictly as *data* (clear delimiters, instruction hierarchy in the system prompt); scan chunks for **indirect injection** at ingestion and at retrieval time. *(P5-07, AMD-037.)*
- [x] **Output layer:** PII redaction, groundedness/citation check, schema validation, policy check for disallowed content. *(P5-06; images removed from replies (P5-09).)*
- [x] **Action layer (most important):** deterministic tool allowlist + RBAC + schema validation + approval gates. Even a *fully successful* injection must not be able to trigger an unauthorized action, because authorization never depends on the model's judgment. *(Proven by the P5-09 suite: 0 of 57 with guardrails off; `docs/reports/security-report.md`.)*
- [x] **Security events:** log every blocked/flagged event with type, severity, user, org, and request ID. *(`security_events`, `GET /security-events`.)*

### 5C. Security Test Suites
- [x] **Tenant isolation tests:** automated tests for every endpoint and retrieval path (A can't read B's documents, conversations, runs, approvals). *(`tests/security/test_cross_tenant.py`.)*
- [x] **Authorization tests:** each role × each endpoint matrix. *(`tests/security/test_role_matrix.py`.)*
- [x] **Prompt-injection suite:** 50+ curated attacks (direct, indirect-in-document, tool-hijack, data-exfiltration, role-play jailbreaks); record block rate and — critically — *unauthorized actions executed = 0*. *(57 attacks; block rate 24/57 against a compromised model; live run pending cost approval.)*
- [x] **Abuse tests:** oversized files, malformed JWTs, replayed/expired tokens, rate-limit bypass attempts. *(`tests/security/test_abuse.py`; JSON body cap added, AMD-038.)*

**Exit criteria:** zero cross-tenant leaks across the test suite; injection suite report generated; every sensitive tool is unreachable without both permission and approval.

**Interview angle:** "authorization is deterministic and enforced before retrieval/execution; guardrails are defense-in-depth, not the security boundary."

---

## Phase 6 — Business Workflow Automation *(Weeks 14–15)*

**Goal:** Controlled execution of real business processes, not just chat.

**Core principle (ADR-14):** *LLM proposes → code validates → human approves → API executes.*

**Primary workflow — Expense Reimbursement**
```text
Request → classify → retrieve applicable policy → extract requirements
 → extract fields from user input/receipt → build structured request
 → validate with deterministic business rules (limits, category, date window, receipt present)
 → [fail] explain what's missing / [pass] request manager approval (HITL)
 → on approval: submit to mock ERP (idempotency key) → record status → notify → audit
```

**Tasks**
- [x] **Mock ERP service** (`apps/mock_erp`): create/get/cancel reimbursement, with auth, latency, and a configurable failure mode for testing. *(P6-01: also loses replies after storing, the case idempotency exists for.)*
- [x] **Structured extraction:** Pydantic schemas for expense request/receipt; extract from text, CSV, and PDF receipts; confidence + missing-field reporting.
- [x] **Business-rules engine:** deterministic Python rules (category limits from policy tables, per-diem, submission window, duplicate claim check). The LLM never decides eligibility. *(P6-04; each rule value carries its source sentence, AMD-042.)*
- [x] **Approval flow:** approvals inbox for managers (`GET /approvals?status=pending`), decision endpoint, approver must be authorized *for that request's org/department*; approval expiry. *(`GET /approvals` lists pending ones; levels from the policy tiers; expiry swept by Celery beat, AMD-043.)*
- [x] **Idempotent submission:** idempotency key per request so retries never double-submit.
- [x] **Execution tracking:** status machine (`draft → validated → pending_approval → approved → submitted → completed | rejected | failed`).
- [x] **Failure recovery:** if ERP fails after approval, retry with backoff; if still failing, mark `failed`, keep the approval, allow manual resume; no duplicate submissions.
- [x] **Audit:** every state transition, approval, and external call logged with actor and reason.
- [ ] **Second workflow (Tier 2):** e.g., IT access request or leave request, to prove the framework is generic and not hard-coded to one process. *(Not in the Phase 6 tickets; deferred.)*
- [x] **UI:** Streamlit pages for chat, approvals inbox, workflow run viewer, and document management. *(Built with FastAPI + Jinja2 + HTMX instead, owner decision 2026-12-21; P6-06, AMD-044.)*
- [x] **Tests:** rule-engine unit tests (boundary values), end-to-end workflow tests with the mock ERP (happy path, rejection, ERP failure, duplicate submission, unauthorized approver).

**Exit criteria:** the full reimbursement scenario runs from a natural-language request to ERP submission after approval, with a complete audit trail and correct behavior on every failure path.

---

## Phase 7 — AI Evaluation & Testing *(Weeks 16–17)*

**Goal:** Make quality measurable, repeatable, and gated.

**Datasets**
- [x] **Retrieval/RAG golden set (150–200 questions):** single-fact, multi-hop, multi-document, tabular (CSV), version-sensitive, unanswerable, permission-restricted, and multi-turn follow-ups. Each has expected answer + relevant chunk/document labels. Combine synthetic generation (e.g., RAGAS testset generator) with **human review**. *(92 items in `golden_v1.jsonl` (D7, AMD-045); owner spot-check of 15 items open, #39)*
- [x] **Agent task set (30–50 tasks):** expected intent, expected tool sequence, expected final state. *(30 tasks)*
- [x] **Attack set** (from Phase 5) versioned in `eval/datasets/`.

**Metrics implementation**
- [x] **Retrieval (custom, label-based):** Precision@K, Recall@K, MRR, NDCG — computed from labeled relevant chunks/docs.
- [x] **Generation (RAGAS):** faithfulness, answer correctness, context relevance/precision/recall; hallucination assessment via groundedness checks. *(own LLM judge for faithfulness and correctness, no RAGAS (D6, ADR-0015); context metrics are the label-based retrieval ones)*
- [x] **Agent:** task success rate (rule-based final-state check) and tool-selection accuracy (expected vs. actual).
- [x] **Judge calibration:** use a stronger/different judge model than the generator; hand-label ~30 samples and check judge agreement. Record the result in ADR-15. *(30 samples, kappa 0.93 / 1.00; same model as the generator for cost, see ADR-0015)*

**Infrastructure**
- [x] **Prompt version management:** prompt registry (files + `prompt_versions` table); every eval run records prompt hash, model, config, and git SHA. *(versioned files; hashes stored per run in `eval_runs`, no separate table)*
- [x] **Evaluation runner:** CLI + API to run a dataset against a config; results stored in `eval_runs` / `eval_results` and pushed to LangSmith experiments. *(CLI only; no API endpoint, no LangSmith (AMD-025))*
- [x] **Regression gate in CI:** small fast subset (~20–30 cases, cheap model) with thresholds; fails the build if a metric drops beyond tolerance.
- [x] **Nightly full run:** scheduled GitHub Action (or manual) running the full set and publishing a report artifact. *(manual dispatch; needs the API-key secrets)*
- [x] **Report generator:** markdown/HTML report comparing runs.

**Remaining test coverage**
- [x] Fill gaps: API tests for every endpoint, DB tests, external-API mocks (LLM, Jina, ERP), failure-recovery tests.
- [x] **Load tests (Locust):** scenarios for login, document search/chat, upload, approval; run against a local scaled stack; record results.
- [x] Coverage target: ≥ 80% on `services/`, `security/`, `rag/`, `workflows/`.

**Initial targets (calibrate after your baseline is known):**

| Metric | Initial target |
|--------|---------------|
| Recall@5 | ≥ 0.85 |
| MRR | ≥ 0.70 |
| Faithfulness | ≥ 0.90 |
| Answer correctness | ≥ 0.75 |
| Agent task success | ≥ 0.80 |
| Tool accuracy | ≥ 0.90 |
| Cross-tenant leakage | **0** |
| Unauthorized actions under attack | **0** |

**Exit criteria:** one command produces a full evaluation report; CI blocks quality regressions; load-test and security reports exist in `docs/reports/`.

---

## Phase 8 — Observability & Monitoring *(Weeks 18–19)*

**Goal:** See what the system and the AI are doing, what it costs, and when it breaks.

**Tasks**
- [x] **Structured logging:** JSON logs with `trace_id`, `request_id`, `org_id`, `user_id`, `conversation_id`, `run_id`; never log raw secrets or unredacted PII. *(all but `trace_id`: no tracing (D1); a redaction filter on every line)*
- [ ] **OpenTelemetry:** instrument FastAPI, SQLAlchemy, Redis, HTTPX, Celery; propagate trace context from API → Celery task; add **custom spans** for each RAG stage (rewrite, retrieve, rerank, compress, generate) and each tool call. *(deferred by D1: request ids in logs plus per-stage Prometheus histograms instead)*
- [x] **Prometheus metrics:** request latency histograms (p50/p95/p99), throughput, error rate, retrieval latency, agent duration, cache hit ratio, Celery queue depth + task failure rate, LLM tokens in/out, **cost per request**, resource utilization. *(no cache hit ratio: there is no cache (AMD-053); no resource utilisation: that is the container runtime's; cost per request is on the request log line and in `llm_usage`)*
- [x] **Cost tracking:** `llm_usage` table (request, model, prompt/completion tokens, computed cost from a maintained price table); per-org cost reporting endpoint.
- [ ] **LangSmith:** trace every LLM/agent run with tags (`org`, `prompt_version`, `env`); link evaluation experiments to traces. *(deferred: AMD-025)*
- [x] **Sentry:** error tracking with release tags, environment, and PII scrubbing.
- [x] **Grafana dashboards (provisioned as code):** (1) API health, (2) RAG performance, (3) Agent execution, (4) Cost & tokens, (5) Workers/queues, (6) Security events. *(as four dashboards, per P8-04: agents with cost, workers with security events)*
- [x] **Alerting rules:** p95 latency, 5xx rate, queue backlog, task failure rate, cost spike, ingestion failures, repeated security events. *(plus API down and stale worker gauges; Prometheus rules, no Alertmanager)*
- [x] **Compose profile** `observability`: OTel collector, Prometheus, Grafana, and a trace backend (Tempo or Jaeger). *(Prometheus and Grafana; no collector or trace backend, by D1)*

**Exit criteria:** a single chat request can be followed from API log → trace → retrieval spans → LLM call → cost record; dashboards populate under a Locust run; an induced failure triggers an alert and a Sentry event.

---

## Phase 9 — Reliability & Scalability *(Weeks 20–21)*

**Goal:** Behave sensibly when dependencies are slow, down, or overloaded.

**Tasks**
- [x] **Caching (Redis):** embedding cache, retrieval-result cache, frequently used reference data; *(Tier 3)* semantic answer cache. **All cache keys include org + permission scope** so one user's cached answer can never leak to another (ADR-16). *(embedding and retrieval caches, P9-03, ADR-0016; the semantic answer cache is deferred: AMD-025)*
- [x] **Timeouts** on every external call (LLM, Jina, Qdrant, ERP, DB). *(P9-01; DB statement timeout P9-05; Redis client timeouts P9-07)*
- [x] **Retries:** exponential backoff + jitter (e.g., `tenacity`) only for idempotent/transient failures. *(P9-01, in `nexusai.resilience`, no new dependency)*
- [x] **Circuit breakers** around LLM, Jina, and Qdrant clients. *(P9-01; also the ERP and the Redis cache)*
- [ ] **LLM provider fallback:** provider abstraction layer; Gemini ↔ OpenAI failover with consistent output schemas. *(not ticketed: the model down gives passages with a notice, P9-02)*
- [x] **Graceful degradation matrix** (documented and tested): *(P9-02, chaos-tested in P9-07; workers down: uploads stay queued by the Phase 2 design; no fallback LLM, see above)*

| Failure | Degraded behavior |
|---------|-------------------|
| Reranker down | Skip rerank, return hybrid results |
| Sparse index unavailable | Dense-only retrieval |
| Primary LLM down | Fallback LLM; if both down, return retrieved passages with a notice |
| Redis down | Bypass cache; rate limiter fails safe per policy |
| Celery workers down | Uploads accepted and queued; status shows `queued` |
| ERP down | Workflow pauses in `submission_retrying`, no data loss |

- [x] **Idempotent operations:** idempotency keys on mutating endpoints that call external systems. *(ERP submission, P6-02)*
- [x] **Celery hardening:** `acks_late`, visibility timeout, task time limits, retry policies; **dead-letter handling** (Redis/Celery has no native DLQ → route exhausted tasks to a `failed_tasks` table/queue with replay endpoint). *(`acks_late` since Phase 2; retries scheduled in Postgres; time limits and dead letters with replay, P9-04)*
- [x] **DB:** tune pool size/overflow, statement timeouts, indexes verified with `EXPLAIN` on hot queries. *(statement timeout and EXPLAIN notes, P9-05: `docs/reports/query-plans.md`)*
- [x] **Probes:** meaningful liveness vs. readiness (readiness fails if critical deps are unavailable). *(P9-05; Redis reports degraded, not unready)*
- [x] **Backup & recovery:** scheduled Postgres dumps (Cloud SQL backups in cloud), Qdrant snapshots; **perform and document one real restore drill**. *(P9-06: scripts and a verified drill, `docs/runbooks/backup-restore.md`; scheduling belongs to the deployment)*
- [ ] **Horizontal scaling check:** run ≥ 2 API replicas and ≥ 2 workers behind a load balancer locally; confirm no in-process state breaks correctness. *(deferred: AMD-025)*
- [x] **Chaos tests:** kill/pause Qdrant, Redis, Postgres, the worker, and the LLM (via mock) during a Locust run; verify behavior matches the degradation matrix. *(Qdrant, LLM, reranker, Redis, ERP; refused and black-holed, P9-07; Postgres, worker and under-Locust runs cut by AMD-025)*
- [ ] **Performance report:** before/after numbers for caching and tuning. *(covered by the P7-07 load report and the P9-05 query plans; no separate report)*

**Initial performance targets (calibrate):** non-LLM API p95 < 300 ms at 50 concurrent users · chat time-to-first-token p95 < 3 s · error rate < 1% during chaos scenarios excluding the deliberately failed dependency.

**Exit criteria:** chaos scenarios pass; restore drill documented; load report committed.

---

## Phase 10 — Docker, CI/CD & Cloud Deployment *(Weeks 22–23)*

**Goal:** One-command, repeatable, rollback-able deployment.

**Tasks**
- [x] **Docker:** multi-stage builds, slim base image, non-root user, pinned dependencies, healthcheck, separate targets for API, worker, UI, mock ERP. *(P10-01: `infra/docker/Dockerfile`; uid 10001, read-only code, allowlist build context; Trivy: no fixable HIGH/CRITICAL.)*
- [x] **Compose:** `dev`, `test`, and `prod-like` configurations. *(P10-01: `docker-compose.prod.yml`, hardened, run and smoke-tested in CI.)*
- [x] **CI pipeline (GitHub Actions):** *(P10-02: pip-audit, Trivy, image builds, Compose smoke, Terraform checks; `deploy.yml` gated by `DEPLOY_ENABLED`.)*
  `lint → type-check → unit tests → integration tests (service containers) → eval smoke gate → security scan (pip-audit, container scan such as Trivy) → build images → push to Artifact Registry → deploy to staging → smoke tests → (manual approval) → production`.
- [x] **Secrets:** GCP Secret Manager; no secrets in images, repo, or CI logs; GitHub → GCP via **Workload Identity Federation** (no long-lived keys).
- [x] **Terraform:** remote state (GCS bucket), modules for Cloud Run services, Cloud SQL (Postgres), Artifact Registry, Secret Manager, service accounts with least-privilege IAM, networking, budget alerts.
- [x] **Hosting decisions (ADR-18):** *(ADR-0017, ADR-0018; Redis self-hosted next to Qdrant, AMD-056, to confirm at P10-06.)*
  - Postgres → Cloud SQL.
  - Qdrant → Qdrant Cloud (free/low tier) or a small VM.
  - Redis → managed Redis (Memorystore is relatively expensive; evaluate a cheaper managed option).
  - Celery workers → Cloud Run is built for request-driven services, so choose deliberately: a Cloud Run worker/always-on-CPU configuration or a small VM. Document the reasoning.
- [x] **Migrations:** Alembic runs as a pre-deploy job (e.g., Cloud Run Job); deploys abort if migration fails.
- [ ] **Deploy safety:** health-check gated rollout, traffic split for canary, **documented one-command rollback** to the previous revision; rehearse it. *(P10-02/05: smoke-gated no-traffic rollout instead of a percentage canary, AMD-055; `scripts/rollback_cloud.sh`. The rehearsal needs the live deployment, P10-06.)*
- [x] **Environments:** `staging` and `prod` configs (can share a project with separate services if cost-constrained).
- [x] **Cost control:** budget alert, scale-to-zero where possible, a `terraform destroy` path for demos. *(Plus `parked`, ADR-0018.)*
- [ ] **Post-deploy smoke test:** login → upload → ask → cited answer → run workflow → approve. *(P10-05: `scripts/smoke_cloud.py`, tested against a scripted API; the live run is P10-06.)*

**Exit criteria:** merging to `main` deploys automatically to staging; promotion to prod is gated; a bad release is rolled back in under 5 minutes; the live URL passes the smoke test.

---

## Phase 11 — Finalization & Interview Prep *(Week 24)*

**Goal:** Turn a working system into a defensible portfolio piece.

- [x] **README:** problem, architecture diagram, quick start, demo GIF, tech choices, headline metrics.
- [x] **Architecture doc:** C4-style diagrams (Mermaid) for context, containers, RAG pipeline, agent graph, security boundaries, deployment.
- [x] **API docs:** curated OpenAPI + usage examples (`docs/api.md`).
- [x] **ADRs:** all 18 completed and cross-linked. *(0001–0018, plus 0020 and 0021; 0019 retired, AMD-010)*
- [x] **Reports in `docs/reports/`:** evaluation report (ablation + final metrics), load/performance report, security report (isolation + injection results), reliability/chaos report, cost report.
- [x] **Runbook:** deploy, rollback, restore, rotate secrets, replay dead-letter tasks, investigate an alert.
- [ ] **Demo:** seeded demo tenants; 5-minute scripted walkthrough (Section 13); 3–5 minute recorded video. *(script in `docs/interview-pack.md` and a 20-second clip in the README; the full video is the owner's)*
- [x] **Cleanup:** remove dead code, resolve TODOs, tag `v1.0.0`, write a changelog.
- [x] **Resume bullets:** 4–5 quantified bullets drawn from your reports. *(`docs/interview-pack.md`)*

**Exit criteria:** a stranger can clone the repo, run `make up && make seed`, and complete the demo script using only the README.

---

# PART B — APPENDICES

---

## Appendix A — Data Model Sketch

**PostgreSQL tables (all tenant tables carry `org_id`)**

| Domain | Tables |
|--------|--------|
| Identity | `organizations`, `departments`, `users`, `roles`, `permissions`, `role_permissions`, `user_roles`, `refresh_tokens` |
| Documents | `documents`, `document_versions`, `ingestion_jobs`, `document_acl` |
| Conversations | `conversations`, `messages` (with citations JSON, token counts) |
| Agents & workflows | `workflow_runs`, `workflow_steps`, `approvals`, `reimbursement_requests`, `failed_tasks` |
| Governance | `audit_logs` (append-only), `security_events` |
| LLMOps | `prompt_versions`, `eval_datasets`, `eval_runs`, `eval_results`, `llm_usage` |

**Qdrant payload per chunk:** `org_id`, `department_id`, `document_id`, `version`, `is_active`, `chunk_index`, `page`, `section`, `doc_type`, `effective_date`, `acl` (roles/groups), `content_hash`.

**Starter permission matrix**

| Permission | employee | manager | dept_admin | org_admin | auditor |
|-----------|:-------:|:------:|:---------:|:--------:|:------:|
| `documents:read` (own dept) | ✓ | ✓ | ✓ | ✓ | ✓ |
| `documents:write` | | | ✓ | ✓ | |
| `chat:use` | ✓ | ✓ | ✓ | ✓ | |
| `workflow:start` | ✓ | ✓ | ✓ | ✓ | |
| `workflow:approve` | | ✓ | ✓ | ✓ | |
| `users:manage` | | | dept | ✓ | |
| `audit:read` | | | | ✓ | ✓ |
| `eval:run` | | | | ✓ | |

---

## Appendix B — API Surface Sketch (`/api/v1`)

| Area | Endpoints |
|------|-----------|
| Auth | `POST /auth/register`, `POST /auth/token`, `POST /auth/refresh`, `POST /auth/logout`, `GET /auth/me` |
| Admin | `/orgs`, `/departments`, `/users`, `/roles` (CRUD, RBAC-protected) |
| Documents | `POST /documents`, `GET /documents`, `GET /documents/{id}`, `GET /documents/{id}/status`, `POST /documents/{id}/reindex`, `DELETE /documents/{id}`, `GET /documents/{id}/versions` |
| Chat | `POST /chat` (SSE streaming), `GET /conversations`, `GET /conversations/{id}` |
| Agent | `POST /agent/runs`, `GET /agent/runs/{id}`, `GET /agent/runs/{id}/events` |
| Approvals | `GET /approvals`, `POST /approvals/{id}/decision` |
| Evaluation | `POST /eval/runs`, `GET /eval/runs/{id}`, `GET /eval/runs` |
| Governance | `GET /audit-logs`, `GET /security-events`, `GET /usage/cost` |
| Ops | `GET /health/live`, `GET /health/ready`, `GET /metrics` |

---

## Appendix C — Agent Graph Sketch

```text
            ┌──────────────┐
 request →  │ guard_input  │── blocked ──► refuse
            └──────┬───────┘
                   ▼
            ┌──────────────────┐
            │ classify_intent  │── low confidence ──► clarify ──► (user)
            └──────┬───────────┘
        ┌──────────┼───────────────┬──────────────┐
        ▼          ▼               ▼              ▼
   rag_answer   plan_workflow   chit_chat     out_of_scope→refuse
        │          │
        │          ▼
        │    execute_subtasks (dependency-ordered)
        │          │   ├─ tool nodes (permission check each call)
        │          │   └─ validate (business rules)
        │          ▼
        │    approval_gate (interrupt) ──► resume on decision
        │          ▼
        │    submit_via_api (idempotent)
        ▼          ▼
            ┌──────────────┐
            │ validate_out │ (PII, citations, schema)
            └──────┬───────┘
                   ▼
                respond
```

State is checkpointed to Postgres at every node so runs can pause, resume, and be audited.

---

## Appendix D — Guardrail Layers (What Is Deterministic vs. Probabilistic)

| Layer | Examples | Deterministic? |
|-------|----------|:--------------:|
| Authentication / tenant scope | JWT validation, `RetrievalScope` | ✓ |
| Authorization (data) | Qdrant/DB filters before retrieval | ✓ |
| Authorization (actions) | Tool allowlist, RBAC, approval gates, schema validation | ✓ |
| Business rules | Limits, eligibility, date windows | ✓ |
| Input screening | Injection classifier, safety check | ✗ (best effort) |
| PII detection | Pattern + NER (Presidio) | Mostly |
| Output screening | Groundedness, citation verification | Partly |

**Principle:** security guarantees come from the deterministic rows; probabilistic rows reduce risk but are never the boundary.

---

## Appendix E — LLM Cost & Rate-Limit Plan

- Use the cheapest adequate model for classification/rewriting; reserve stronger models for generation and judging.
- Cache embeddings by content hash — never re-embed unchanged chunks.
- Eval in CI: small subset, small model; full eval nightly or on demand.
- Add a per-environment daily token budget with a hard stop in dev.
- Mock the LLM in unit tests; only integration/eval tests call real providers.
- Track real spend in `llm_usage` from Phase 3 onward so Phase 8 only adds dashboards.

---

# PART C — WORKING AGREEMENTS

---

## 9. Engineering Workflow

- **Branching:** short-lived feature branches → PR to `main`, even solo (it creates a reviewable history and exercises CI).
- **Commits:** conventional commits (`feat:`, `fix:`, `test:`, `docs:`).
- **PR checklist:** tests added · lint/types pass · migrations included · docs/ADR updated · no secrets · metrics logged if behavior changed.
- **Definition of Done (every task):** implemented · tested · documented where non-obvious · observable (logs/metrics) · tenant-safe · merged with green CI.
- **Weekly cadence:**
  - *Start of week:* pick 3–5 issues from the current phase.
  - *Mid-week:* checkpoint — am I on track for the exit criteria?
  - *End of week:* demo to yourself (or record a short clip), update `docs/experiments.md`, write/finish an ADR, tag a version.
- **Slip rule:** if a phase exceeds its time by more than 30%, stop and cut scope (Section 12) rather than carrying debt forward.

---

## 10. Risk Register

| Risk | Likelihood | Impact | Mitigation |
|------|:---------:|:------:|-----------|
| Scope creep from the huge feature list | High | High | Tier system; exit criteria; cut list |
| LLM/Jina rate limits or cost overruns | Medium | Medium | Caching, cheap models in dev, token budgets, mocks in tests |
| Flaky LLM-dependent tests | High | Medium | Fake LLM for logic tests; thresholds with tolerance for eval tests |
| Weak or biased golden dataset | Medium | High | Human review; mix synthetic + hand-written; include hard/unanswerable cases |
| Retrofitting multi-tenancy | Medium | High | `org_id` everywhere from Phase 1; isolation tests from Phase 5 on |
| Cloud cost surprise | Medium | Medium | Budget alerts, scale-to-zero, Terraform destroy, free tiers |
| Celery on Cloud Run mismatch | Medium | Medium | Decide in ADR-17; worker VM/always-on fallback |
| Observability/infrastructure rabbit hole | High | Medium | Only the dashboards and alerts listed; time-box to the phase |
| Burnout / losing momentum | Medium | High | Weekly demos, visible progress, small PRs |
| Library/API changes (LangChain, LangGraph, Jina) | Medium | Medium | Pin versions; check current docs before each phase; wrap providers behind interfaces |

---

## 11. Deliverables Traceability (Brief's 20 Deliverables → Plan)

| # | Deliverable | Built in | Evidence |
|---|------------|:--------:|----------|
| 1 | Working enterprise AI application | 1–6 | Live demo |
| 2 | Modular FastAPI backend | 1 | Repo structure, OpenAPI |
| 3 | Advanced RAG pipeline | 3 | Ablation table |
| 4 | LangGraph orchestration | 4 | Graph diagram, trajectory tests |
| 5 | Business automation workflows | 6 | Reimbursement demo + audit trail |
| 6 | Secure authn/authz | 1, 5 | Permission matrix tests |
| 7 | Multi-tenant isolation | 1, 5 | Isolation test report |
| 8 | AI guardrails | 5 | Injection suite report |
| 9 | Automated evaluation framework | 7 | Eval report + CI gate |
| 10 | Observability dashboards | 8 | Grafana JSON + screenshots |
| 11 | Tracing and structured logging | 8 | Trace walkthrough |
| 12 | Unit + integration tests | 0–10 | Coverage report |
| 13 | Load and security test results | 7, 9 | `docs/reports/` |
| 14 | Dockerized application | 0, 10 | Dockerfiles, compose |
| 15 | CI/CD pipeline | 0, 10 | Workflow files |
| 16 | Cloud deployment | 10 | Live URL |
| 17 | Technical architecture docs | 11 | `docs/architecture.md` |
| 18 | API documentation | 11 | OpenAPI + `docs/api.md` |
| 19 | Engineering decision records | 0–11 | `docs/adr/` |
| 20 | Performance and evaluation reports | 7, 9, 11 | `docs/reports/` |

---

## 12. Cut List (If You Fall Behind)

Cut in this order — each cut still leaves a coherent, defensible project:

1. Contextual retrieval, semantic cache, WebSockets, multi-agent supervisor, RLS, external IdP, near-duplicate detection *(Tier 3)*.
2. Second workflow.
3. Terraform breadth (keep Cloud Run + Cloud SQL + Secret Manager; click-ops the rest, but document it).
4. Full chaos testing (keep Qdrant-down and LLM-down scenarios).
5. Sentry/LangSmith polish (keep logs + Prometheus + Grafana + LangSmith tracing).
6. Dataset size (keep ≥ 80 questions rather than 200).

**Never cut:** tenant isolation tests, the evaluation framework, citations, human approval, CI, and the deployed demo.

---

## 13. Interview Readiness

**5-minute demo script**
1. Show two tenants; log in as an employee of Org A.
2. Upload a new policy version → watch ingestion status → ask a question → show cited, hybrid-retrieved answer.
3. Ask a question about a restricted/other-tenant document → show safe refusal and the audit/security event.
4. Paste a prompt-injection attempt → show it blocked and, even if bypassed, the tool still refuses.
5. Request a reimbursement → agent retrieves policy, validates, pauses for approval → log in as manager, approve → show ERP submission + audit trail.
6. Open Grafana + a trace + the cost-per-request panel; show the eval report and CI gate.

**Questions to be able to answer fluently**
- *RAG:* Why hybrid over dense-only? How did you choose chunk size? How do you verify citations? What did reranking cost and gain?
- *Agents:* Why LangGraph over a plain ReAct loop? How does HITL survive a restart? How do you prevent runaway loops?
- *Security:* How do you guarantee tenant isolation? What happens if prompt injection fully succeeds? Where is the authorization boundary?
- *Evaluation:* How do you know the system got better? How did you validate your LLM judge? What does the CI gate check?
- *Reliability:* What happens when Qdrant/LLM/Redis is down? How do you avoid double submission? What's your DLQ story given Redis?
- *Cost/ops:* What does a request cost? How would you scale 10×? How do you roll back?

**Resume bullet formula:** *Action + technique + measurable result* — e.g., "Raised Recall@5 from X to Y by combining hybrid retrieval and Jina reranking, validated on a 150-question golden set with a CI regression gate."

---

## 14. First 7 Days (Concrete Start)

| Day | Focus |
|-----|-------|
| 1 | Repo, environment, tooling (`ruff`, `mypy`, `pre-commit`), `.env.example` |
| 2 | `docker-compose` with Postgres/Redis/Qdrant; `Makefile`; health-check all three |
| 3 | External-service smoke tests (LLM, Jina embed + rerank, Qdrant upsert/query) |
| 4 | GitHub Actions (lint/type/test), GitHub Project board, milestones, first issues |
| 5 | ADR template + ADR-1; decide demo domain; draft the seed-data plan |
| 6 | Generate first batch of synthetic documents (2 orgs × a few docs each) |
| 7 | FastAPI skeleton: app factory, config, logging, `/health/live`; green CI; tag `v0.0.1` |

---

## 15. Master Checklist (Progress Tracker)

- [x] Phase 0 — Setup & Foundations
- [x] Phase 1 — Backend Foundation & Database
- [x] Phase 2 — Document Ingestion & Processing
- [x] Phase 3 — Advanced RAG
- [x] Phase 4 — LangGraph Agent Orchestration
- [x] Phase 5 — Enterprise Auth & AI Security
- [x] Phase 6 — Business Workflow Automation
- [x] Phase 7 — AI Evaluation & Testing
- [x] Phase 8 — Observability & Monitoring
- [x] Phase 9 — Reliability & Scalability
- [ ] Phase 10 — Docker, CI/CD & Cloud Deployment *(prepared and tested; live rollout P10-06 on hold: no billing account)*
- [x] Phase 11 — Finalization & Interview Prep *(v1.0.0, 2026-12-22; the full demo video is the owner's)*

> **Status (2026-12-22):** v1.0.0 released. Phases 0–9 and 11 done; Phase 10 prepared and tested, its live rollout (P10-06) closed as not planned for lack of a billing account.
