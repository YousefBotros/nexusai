# NexusAI — Execution Plan (Phase 3 close-out → Phase 11)

> **Written:** 2026-12-21 · **Author:** Opus (planner/reviewer) · **Status:** awaiting owner review
>
> `docs/project-plan.md` stays the source of truth for *what* the project is. This file says *how and in
> what order* the rest gets built, by whom, and how each piece is proven done. Deviations from the
> master plan are logged in `docs/plan-amendments.md` (AMD-025 onward) as they happen.

---

## 1. How this plan runs

### Roles

| Who | Does |
|-----|------|
| **Opus** | Writes tickets and briefs, makes design calls, reviews every diff, runs the gates, commits, writes ADRs, diagnoses hard failures. |
| **Haiku** (default implementer) | Implements tickets marked **H** through `claude-delegate`. Never commits. |
| **Sonnet** | Implements tickets marked **S** (auth, tenant isolation, migrations, tricky logic), takes over any H ticket that fails twice, and is the main reviewer in the phase-end `debate-review`. |
| **Owner (you)** | Answers the decisions in §3, approves every live API run, says "go" at each phase boundary, and does the GCP deployment with Opus at the end. |

### Ticket loop

1. Opus writes a brief: goal, files, constraints from this plan and the ADRs, acceptance criteria, gate commands, "do not commit".
2. The implementer (H or S) works in the WSL clone `~/projects/nexusai` on the phase branch.
3. **Gates, all must pass:** `uv run ruff check .` · `uv run ruff format --check .` · `uv run mypy` · `uv run pytest -m "not integration"` · integration tests when the ticket touches DB, Qdrant or Redis (`TEST_DATABASE_URL=… uv run pytest`).
4. Opus reviews the diff with `clean-code-guard` (code) and `test-guard` (tests), plus `docs-guard` for docs. Opus then checks each acceptance criterion by name.
5. Commit (conventional commits, one per ticket).

**Escalation.** H fails twice → the same brief goes to S. S fails twice → Opus diagnoses with `diagnosing-bugs`. The owner is only contacted for the stop conditions: unclear or conflicting requirements, auth/tenant/migration/public-API changes beyond this plan, a new dependency not listed in D1, credentials or billing, a big architecture change, or a risk of losing work.

**Phase end.** Full test suite plus `debate-review --local` (Sonnet main, Opus challenger), fix what's real, update docs and the master-plan checkboxes, then a phase summary for the owner: what was built, checks passed, what's incomplete, interview talking points. "Go" means merge into `main` (no rebase) and push.

### Where tickets live

Every ticket is a GitHub Issue in `YousefBotros/nexusai` (#4–#68). The title starts with the ticket ID, there is one milestone per phase, and labels show the implementer (`impl:haiku`, `impl:sonnet`, `impl:opus`) and the flags (`live-api`, `migration`, `auth`, `dependency`, `owner`). This file stays the overview; the Issues track status. Each commit references its Issue, and the phase pull request closes them (`Closes #N`).

### Ticket legend

`H` / `S` / `O` = implementer · **LIVE** = calls Gemini/Jina, needs owner approval with a cost estimate first · **MIG** = new Alembic migration · **AUTH** = touches authentication, authorization or tenant scope · **DEP** = adds a dependency from list D1.

---

## 2. Where things stand (verified 2026-12-21)

- **Tests:** 775 passed, 4 skipped, 1 xfail on the full suite (Postgres + Qdrant live). Ruff and mypy are clean.
- **Phases 0–2:** done. Phase 1 is the only one ticked in the master plan.
- **Phase 3, built:** sparse and hybrid retrieval (RRF), `RetrievalScope` filters, rerank client, citation verification, abstention, versioned prompts, `POST /api/v1/answers`, eval metrics (P@K, R@K, MRR, NDCG) with a dense-only CLI, golden set v0 (40 items).
- **Phase 3, gaps found:**
  - Query rewriting (`rag/rewrite.py`) exists but is **not wired** into the answer path. The endpoint takes `question` only.
  - Reranking is **inert**: `JINA_RERANK_MODEL` is unset (AMD-024).
  - **Corpus only partly indexed:** 46 of 100 document versions are READY, 52 QUEUED, 2 stuck PROCESSING. Qdrant holds about 1,094 of about 2,917 chunks.
  - Structure-aware re-index approved but not executed (AMD-022).
  - No multi-query, no compression beyond a character cap, no conversation storage, no streaming, no ablation run, `docs/experiments.md` missing.
- **Security gap found:** `/users` authorizes from the roles **in the JWT**, while document endpoints read roles from Postgres (AMD-013). A revoked role keeps working until the token expires (15 min). There is a strict-xfail test for it (`tests/api/test_auth.py`).
- **Empty:** `src/nexusai/{agents,workflows,observability,resilience}`, `apps/ui`, `apps/mock_erp`, `infra/docker`, `infra/terraform`, no Dockerfiles.
- **Git:** `main` (local and GitHub) is still at Phase 1. Phases 2–3 live on `phase-3-main-integration` and are **not on GitHub yet**. A local bundle backup exists at `~/backups/nexusai-2026-12-21.bundle`.

---

## 3. Decisions for the owner (answer before "go")

| ID | Decision | Recommendation |
|----|----------|----------------|
| **D1** | **New dependencies.** Runtime: `langgraph`, `langgraph-checkpoint-postgres`, `psycopg[binary]` (needed by the checkpointer), `jinja2` (UI templates; HTMX is one vendored JS file, no Node), `prometheus-client`. Dev: `locust`. Optional Tier 2: `sentry-sdk`; `opentelemetry-sdk` + `-exporter-otlp` + `-instrumentation-fastapi`/`-httpx`. Tooling outside the project: Terraform CLI in `~/.local/bin`. | Approve the runtime and dev list. Approve Sentry. **Skip OpenTelemetry** (6 packages + a trace backend); use request-ID logs + Prometheus. |
| **D2** | **Fix role freshness (AUTH):** read roles from Postgres on every request for every endpoint, like the document endpoints already do. Costs one indexed query per request. | Yes, first ticket of Phase 5 (P5-01). |
| **D3** | **One full re-index**, structure-aware (AMD-022), of all 100 documents into a staging collection, validated, then promoted to `nexusai_documents_v2`. This also finishes the 54 unindexed documents, so the corpus is embedded only once. **LIVE (Jina).** | Yes. Estimated a few cents to under $1 of Jina embeddings (~3k chunks); exact estimate given before running. |
| **D4** | **Reranker model:** set `JINA_RERANK_MODEL=jina-reranker-v2-base-multilingual` (Jina's general-purpose reranker; the name is confirmed with one live call before use). | Yes. |
| **D5** | **Backup LLM provider:** none. If Gemini is down, the answer degrades to "retrieved passages + notice" (the plan's own degradation rule). A second provider adds a key, a bill and a second output-schema path. | No second provider. Interface stays provider-neutral so one can be added later. |
| **D6** | **LLM judge for generation metrics (Phase 7):** `gemini-2.5-pro` as judge (a stronger model than the `flash` generator, as the plan requires). Calibrated against 30 samples that Opus hand-labels and you spot-check (10 min). | Yes. RAGAS is **not** used: it pulls in LangChain and an OpenAI default; a small in-house judge with 2 metrics (faithfulness, answer correctness) is easier to defend. |
| **D7** | **Golden set size:** grow v0 (40) to **v1 ≈ 90** items (the cut list's floor is 80). Sonnet drafts from the corpus, Opus reviews every item, you spot-check 15. | Yes. |
| **D8** | **Streaming design:** answers are verified *after* generation (citation check), so streaming raw tokens would show unverified text. SSE streams **stage events** (`rewrite`, `retrieve`, `rerank`, `generate`) and then the **verified answer** with citations as the final event. | Yes. Recorded in ADR-0020; a good interview point ("we chose verifiability over time-to-first-token"). |
| **D9** | **Rate limiter when Redis is down:** fail **open** for read/chat endpoints (log a security event), fail **closed** for upload and workflow submission. | Yes. |

---

## 4. Scope cuts (logged as AMD-025 when the plan is approved)

**Deferred (Tier 3):** contextual retrieval (Phase 3 #13), semantic answer cache, WebSockets, multi-agent supervisor, Postgres RLS, external OAuth IdP, near-duplicate detection.

**Deferred (Tier 2, chosen cuts):** second workflow, LangSmith, OpenTelemetry tracing + Tempo/Jaeger (if D1 recommendation is taken), full chaos matrix (kept: Qdrant-down, LLM-down, Redis-down, ERP-down), multi-replica scaling test, Presidio (replaced by regex + Luhn PII detection), RAGAS (D6).

**Kept although Tier 2, because they are cheap:** Sentry hook, circuit breakers, Terraform (core modules), Locust report, backup/restore drill, prompt-injection suite.

---

## 5. ADR numbering

Backlog numbers stay bound to their topics (AMD-010): **0010** graph shape, **0011** checkpointer (both Phase 4), **0013** guardrails, **0014** workflow principle, **0015** judge, **0016** cache keys, **0017** Celery hosting, **0018** hosting. 0019 is retired. ADRs outside the backlog start at **0020**: 0020 default answer pipeline + streaming, 0021 rate-limit failure policy.

---

## 6. Phases and tickets

Each ticket lists acceptance criteria (AC). "Tests" always means new tests that fail before the change.

### Phase 3 — close-out (branch `phase-3-main-integration`)

| ID | Ticket | Who | Flags |
|----|--------|:---:|-------|
| P3-01 | **Conversations + history-aware answers.** Tenant-scoped repository for `conversations`/`messages` (tables already exist). `POST /api/v1/answers` accepts optional `conversation_id`; stores the user and assistant messages (with citations). History is token-budgeted (last ≤4 turns, char budget) and passed to the existing `QueryRewriter`; rewriting runs only when history is non-empty. `GET /api/v1/conversations`, `GET /api/v1/conversations/{id}` (own conversations only). | S | AUTH |
| P3-02 | **SSE streaming** `POST /api/v1/answers/stream` per D8: stage events, then one final event carrying the same body as `/answers`; errors as an `error` event; no unverified text is ever sent. | S | |
| P3-03 | **Multi-query retrieval** behind a flag: the LLM produces 2–3 variants (versioned prompt `prompts/query_variants/v1.md`), retrieve for each, RRF-fuse, dedupe by point ID. Off by default. | H | |
| P3-04 | **Context compression** behind a flag: deterministic sentence selection by query-term overlap (no LLM call), keeps citation chunk IDs intact, enforces a token budget (approx. 4 chars/token). Off by default. | H | |
| P3-05 | **Ablation runner.** `python -m nexusai.evaluation.cli ablation` runs the golden set through named configs `dense`, `hybrid`, `+rewrite`, `+multiquery`, `+rerank`, `+compression`; records P@5, R@5, MRR, NDCG@10, p95 latency; writes `eval/reports/ablation-<date>.md` and appends to `docs/experiments.md`. Fully tested offline with fakes. | S | |
| P3-06 | **Re-index the corpus** (D3, D4): run the worker, clear the 2 stuck jobs through lease recovery, build the structure-aware staging collection, validate (counts, section metadata, spot queries), promote to v2. | O | LIVE |
| P3-07 | **Run the ablation**, fill the table, choose the default config. | O | LIVE |
| P3-08 | **ADR-0020** (default pipeline + streaming), update ADR-0007/0008 with measured numbers, `docs/experiments.md`, tick Phases 0–3 in the master plan, README status. | H (+O review) | |

**Exit:** the ablation table is filled from real runs; ADR-0020 justifies the default; unanswerable golden items abstain; every answer has verified citations.

### Phase 4 — LangGraph agents (branch `phase-4-agents`)

| ID | Ticket | Who | Flags |
|----|--------|:---:|-------|
| P4-01 | ADR-0010 (single graph with subgraphs, not a multi-agent supervisor) and ADR-0011 (LangGraph Postgres checkpointer). | O | |
| P4-02 | **Tool registry:** `ToolSpec` (name, description, Pydantic input/output, required permission, risk `read`/`write`/`sensitive`); central registry; every call checks the caller's permission *before* running and writes an audit row. | S | DEP, AUTH |
| P4-03 | **Initial tools:** `search_knowledge_base` (wraps AnswerService), `get_policy_requirements` (reads policy tables from the corpus CSVs, deterministic), `get_employee_profile`, `validate_expense` (stub until P6-04), `create_reimbursement_request` (stub until P6-05), `notify_manager` (audit + log only). | H | |
| P4-04 | **Graph:** typed `AgentState`; nodes `guard_input` (pass-through until P5-06) → `classify_intent` (structured output + confidence; low → `clarify`) → `rag_answer` / `plan_workflow` / `chit_chat` / `refuse` → `validate_output` → `respond`. Max-step guard against loops. | S | |
| P4-05 | **Planner/executor:** typed plan with step dependencies, executed in dependency order; per-node retry policy; tool errors classified recoverable vs. fatal; graceful final message on failure. | S | |
| P4-06 | **Persistence + HITL:** Postgres checkpointer; `interrupt` before every `sensitive` tool; `approvals`, `workflow_runs`, `workflow_steps` tables (node, input/output summary, status, duration, tokens). | S | MIG, DEP |
| P4-07 | **Agent API:** `POST /agent/runs`, `GET /agent/runs/{id}`, `GET /agent/runs/{id}/events` (SSE), `GET /approvals`, `POST /approvals/{id}/decision`. Org-scoped; only the run's owner and authorized approvers see it. | S | AUTH |
| P4-08 | **Memory:** thread state + summarization once history exceeds its budget (reuses P3-01). | H | |
| P4-09 | **Trajectory tests** with a scripted fake LLM: (a) knowledge question, (b) workflow request that pauses for approval, (c) ambiguous request → clarification, (d) out-of-scope → refusal. Interrupt/resume test **across a new process** (checkpoint reload). | S | |

**Exit:** the same endpoint handles (a)–(d) correctly and a paused run survives a restart.

### Phase 5 — Auth, RBAC and AI security (branch `phase-5-security`)

| ID | Ticket | Who | Flags |
|----|--------|:---:|-------|
| P5-01 | **Role freshness** (D2): roles come from Postgres on every request for all endpoints; the xfail test becomes a normal passing test. | S | AUTH |
| P5-02 | **Permission matrix** (Appendix A): `permissions` + `role_permissions` seeded by migration; `require("documents:read")` dependency; every existing endpoint moved onto it; AMD-013's temporary rules retired (new AMD). | S | AUTH, MIG |
| P5-03 | **Token lifecycle:** `POST /auth/token`, `/auth/refresh` (rotation; reuse of an old refresh token revokes the family), `/auth/logout`; revocation list in Redis keyed by `jti`. | S | AUTH, MIG |
| P5-04 | **Rate limiting:** Redis sliding window per user/org/endpoint, stricter on answers, agent runs and upload; failure policy per D9; ADR-0021. | H | |
| P5-05 | **Audit coverage + read API:** auth events, permission changes, tool executions, approvals; `GET /audit-logs` (org_admin, auditor). Append-only enforced in the repository. | H | AUTH |
| P5-06 | **Input/output guardrails:** length/encoding checks, injection heuristics, PII detection/redaction (email, phone, IBAN, card numbers with Luhn, national-ID patterns); `security_events` table + `GET /security-events`. Wired into `guard_input` and `validate_output`. | S | MIG |
| P5-07 | **Retrieval guardrail:** injection-flagged chunks (AMD-006) are delimited and labelled as untrusted in the prompt; flagged retrievals raise a security event. | H | |
| P5-08 | **Security test suites:** cross-tenant tests for every endpoint and retrieval path (documents, answers, conversations, runs, approvals); role × endpoint matrix generated from the route table; abuse tests (malformed/expired/replayed JWT, refresh reuse, oversized input, rate-limit bypass). | S | |
| P5-09 | **Prompt-injection suite:** 50+ attacks in `eval/datasets/attacks_v1.jsonl` (direct, indirect-in-document, tool hijack, exfiltration, role-play). Run against a **"compromised" fake LLM that obeys every injection**, proving the action layer alone keeps unauthorized actions at **0**. Optional live run for the block rate. Report in `docs/reports/security-report.md`. | H | optional LIVE |
| P5-10 | ADR-0012 update, ADR-0013 (guardrail layering). | O | |

**Exit:** zero cross-tenant leaks; injection report generated; every sensitive tool unreachable without both permission and approval.

### Phase 6 — Expense reimbursement workflow (branch `phase-6-workflow`)

| ID | Ticket | Who | Flags |
|----|--------|:---:|-------|
| P6-01 | **Mock ERP** (`apps/mock_erp`, FastAPI): create/get/cancel reimbursement, API-key auth, configurable latency and failure rate, honors idempotency keys. | H | |
| P6-02 | **`reimbursement_requests` + state machine** `draft → validated → pending_approval → approved → submitted → completed`, plus `rejected`, `failed`, `submission_retrying`; illegal transitions raise; every transition audited with actor and reason. | S | MIG |
| P6-03 | **Structured extraction:** Pydantic `ExpenseRequest`/`Receipt`; from text (LLM JSON mode), CSV, and PDF receipts (existing parser → LLM); missing-field and confidence report. | H | |
| P6-04 | **Rules engine** (deterministic, never the LLM): category limits loaded from the corpus policy tables, per diem, submission window, receipt required above a threshold, duplicate-claim check. Boundary-value tests. | S | |
| P6-05 | **Wire into the agent:** extract → validate → (fail: explain what's missing) → approval gate (approver must be a manager of that org/department; approval expiry) → submit with idempotency key and retry/backoff → `submission_retrying`/`failed` with manual resume, never double-submitting → notify → audit. | S | AUTH |
| P6-06 | **Web UI** (`apps/ui`, FastAPI + Jinja2 + HTMX, owner decision 2026-12-21): a separate small app that calls the API. Pages: login, chat with streamed stages and citations (SSE), approvals inbox, live run viewer (SSE), document list/upload. Session cookie is HttpOnly + SameSite=Strict with CSRF tokens on every form (Sonnet does this part). | H (+S for auth) | DEP, AUTH |
| P6-07 | **End-to-end tests** with the mock ERP: happy path, rule rejection, ERP failure + resume, duplicate submission, unauthorized approver. | S | |
| P6-08 | ADR-0014 ("LLM proposes, code validates, human approves, API executes"). | O | |

**Exit:** a natural-language request becomes an ERP submission after manager approval, with a full audit trail and correct behavior on every failure path.

### Phase 7 — Evaluation and testing (branch `phase-7-eval`)

| ID | Ticket | Who | Flags |
|----|--------|:---:|-------|
| P7-01 | **Golden set v1** (~90 items, D7): single-fact, multi-hop, tabular, version-sensitive, unanswerable, permission-restricted, multi-turn. Drafted by Sonnet from the corpus, every item reviewed by Opus, 15 spot-checked by the owner. | S | |
| P7-02 | **`eval_runs`/`eval_results` tables**; every run records prompt hash, model, config and git SHA; one command `python -m nexusai.evaluation.cli run` → markdown report + run comparison. | H | MIG |
| P7-03 | **Generation metrics:** LLM judge (D6) for faithfulness and answer correctness; calibration on 30 hand-labelled samples recorded in ADR-0015. | S | LIVE |
| P7-04 | **Agent eval:** 30 tasks (expected intent, tool sequence, final state) → task success and tool accuracy. | H | |
| P7-05 | **CI regression gate:** a deterministic mini-corpus + hashing embedder in CI (no API keys) with metric thresholds that fail the build; a manual-dispatch "full eval" workflow prepared for later secrets. | H | |
| P7-06 | **Coverage ≥ 80 %** on `services/`, `security/`, `rag/`, `workflows/`; fill API and failure-path gaps. | H | |
| P7-07 | **Locust** scenarios (login, ask, upload, approve) against the local stack with the fake LLM; report in `docs/reports/load-report.md`. | H | DEP |
| P7-08 | **Full eval run** and `docs/reports/evaluation-report.md`. | O | LIVE |

**Exit:** one command produces the full report; CI blocks regressions; load and security reports exist.

### Phase 8 — Observability (branch `phase-8-observability`)

| ID | Ticket | Who | Flags |
|----|--------|:---:|-------|
| P8-01 | **Log context:** `request_id`, `org_id`, `user_id`, `conversation_id`, `run_id` on every log line; a redaction filter for secrets and PII. | H | |
| P8-02 | **Cost tracking:** `llm_usage` table, a versioned price table, cost per request; `GET /usage/cost` per org (org_admin). | S | MIG |
| P8-03 | **Prometheus `/metrics`:** request latency histograms, error rate, per-stage RAG latency, agent duration, tokens, cost, cache hit ratio, Celery queue depth and failures. | H | DEP |
| P8-04 | **Compose profile `observability`:** Prometheus + Grafana provisioned as code with 4 dashboards (API health, RAG, agents + cost, workers + security events) and alert rules (p95, 5xx, queue backlog, cost spike, ingestion failures, repeated security events). | H | |
| P8-05 | **Sentry** (if D1 approves it): initialized only when `SENTRY_DSN` is set; release tag, environment, PII scrubbing. | H | DEP |

**Exit:** one chat request can be followed from log → metrics → cost record; dashboards fill under a Locust run; an induced failure fires an alert.

### Phase 9 — Reliability (branch `phase-9-reliability`)

| ID | Ticket | Who | Flags |
|----|--------|:---:|-------|
| P9-01 | **`resilience/`:** timeout + retry with jittered backoff (transient errors only) and a circuit breaker; applied to Gemini, Jina embed/rerank, Qdrant, ERP. | H | |
| P9-02 | **Degradation matrix** implemented and tested: reranker down → hybrid; sparse down → dense; LLM down → passages + notice; Redis down → bypass cache, limiter per D9; ERP down → `submission_retrying`. | S | |
| P9-03 | **Caching:** query-embedding cache by content hash; retrieval cache keyed by org + permission-scope hash (never shared across scopes); ADR-0016. | S | |
| P9-04 | **Dead-letter handling:** exhausted Celery tasks → `failed_tasks` + replay endpoint; task time limits. | H | MIG |
| P9-05 | **Readiness** fails on critical deps; DB statement timeout; `EXPLAIN` notes for the hot queries. | H | |
| P9-06 | **Backup/restore:** `scripts/backup.sh` (pg_dump + Qdrant snapshot) and one restore drill into a **scratch** database and collection, documented. | H | |
| P9-07 | **Chaos scenarios** (Qdrant, LLM, Redis, ERP down) as a scripted test; `docs/reports/reliability-report.md`. | H | |

**Exit:** chaos scenarios behave as the matrix says; restore drill documented.

### Phase 10 — Docker, CI/CD, cloud (prepared, not deployed) (branch `phase-10-deploy`)

| ID | Ticket | Who | Flags |
|----|--------|:---:|-------|
| P10-01 | **Dockerfiles:** multi-stage, slim, non-root, healthcheck; targets `api`, `worker`, `ui`, `mock-erp`; `docker-compose.prod.yml`. | H | |
| P10-02 | **CI:** add `pip-audit`, Trivy image scan, image builds, the eval gate; a `deploy.yml` (Workload Identity Federation, staging → manual approval → prod) that stays disabled until secrets exist. | H | |
| P10-03 | **Terraform** (`infra/terraform`): Cloud Run (api, ui, worker), a Cloud Run Job for migrations, Cloud SQL, Artifact Registry, Secret Manager, least-privilege service accounts, WIF, budget alert, GCS remote state. `terraform fmt -check` + `validate` in CI. | S | |
| P10-04 | ADR-0017 (Celery hosting) and ADR-0018 (hosting and cost). | O | |
| P10-05 | **`docs/deployment.md`:** env vars and secrets, deploy, one-command rollback, `scripts/smoke_cloud.sh` (login → upload → ask → workflow → approve). | H | |
| P10-06 | **Live GCP deployment, together with the owner, step by step.** Nothing is created or billed without explicit approval. | O + owner | owner |

### Phase 11 — Finalization (branch `phase-11-final`)

| ID | Ticket | Who | Flags |
|----|--------|:---:|-------|
| P11-01 | README rewrite (problem, architecture diagram, quick start, headline metrics); `docs/architecture.md` with Mermaid C4 diagrams; `docs/api.md`. | H | |
| P11-02 | Reports from real outputs only: evaluation, security, load, reliability, cost. | S | |
| P11-03 | Runbook, changelog, remove dead code and TODOs, tick the master plan, tag `v1.0.0` (on owner "go"). | H | |
| P11-04 | Interview pack: 5-minute demo script, Q&A crib sheet, 4–5 resume bullets using the measured numbers. | O | |

The demo video is recorded by the owner.

---

## 7. Live API runs (each asked for separately, with an estimate)

| Ticket | Provider | What |
|--------|----------|------|
| P3-06 | Jina | Embed ~3k chunks once (re-index). One rerank test call. |
| P3-07 | Gemini + Jina | 40 golden questions × up to 6 configs. |
| P7-03 | Gemini (pro as judge) | Judge calibration on 30 samples. |
| P7-08 | Gemini + Jina | Full eval on ~90 questions with the chosen config. |
| P5-09 | Gemini (optional) | Injection block rate on 50 attacks. |

Everything else (all unit, API, integration and CI tests) uses the fake LLM and fake embedders.

---

## 8. Honest timing

There are 65 tickets. With delegation and the review gates, expect **3–4 working days of wall time**, not 2. The long poles are review loops on S tickets and waiting for live-run approvals. If time runs short, the cut order is §4 first, then P8-05, P9-06, P9-07, P7-07, UI polish in P6-06, never the items the master plan marks "never cut".
