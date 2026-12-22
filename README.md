# NexusAI

Enterprise intelligence and agentic workflow platform: document intelligence,
advanced RAG with citations, LangGraph agents with human approval, multi-tenant
security, evaluation, observability, and cloud deployment.

Employees ask questions about company policy and get answers that cite the documents they are
allowed to read. They file an expense in a sentence; NexusAI checks it against the written
policy, routes it to the right approver, and submits it to the ERP only after a human approves.

![NexusAI demo: an employee signs in and asks two policy questions; each answer cites the expense policy](docs/images/nexusai-demo.gif)

*20 seconds, recorded on the production images ([MP4](docs/images/nexusai-demo.mp4)).*

## What it does

| Ask | File an expense |
|---|---|
| ![Cited answers to policy questions](docs/images/chat.png) | ![A claim checked against policy, waiting for the manager](docs/images/expense-run.png) |
| Hybrid retrieval with a reranker, filtered by what the asker may read. Answers cite their sources; if the documents don't say, NexusAI says so. | A LangGraph agent turns a sentence into a claim. Deterministic rules from the policy check it; the model proposes, code validates. |
| **Approve** | **Submitted** |
| ![The manager's approval card, with policy, level and notes](docs/images/approvals.png) | ![The claim completed with an ERP reference](docs/images/expenses.png) |
| The manager sees the claim, the policy version and the approval level the amount needs. Nobody approves their own claim. | After approval, the claim goes to the ERP once (idempotent submission) and gets a reference. |

## Measured, not claimed

From [the evaluation report](docs/reports/evaluation-report.md) (92 golden questions, 30 agent
tasks), [the load report](docs/reports/load-report.md) and
[the security report](docs/reports/security-report.md):

| | Result |
|---|---|
| Retrieval recall@5 / MRR | 0.918 / 0.794 |
| Answer correctness (calibrated judge) | 0.875 |
| Restricted documents retrieved | 0 of 92 questions |
| Superseded or draft documents cited | 0 |
| Agent task success | 0.767 (target 0.80, missed; no failure caused harm) |
| Throughput (150 users, provider simulated at 1 s) | 36 req/s, 0 failures; median answer 1.5 s |

## Architecture

```mermaid
flowchart LR
    user(["Browser"]) -->|HTTPS| ui["Web UI<br/>FastAPI + htmx"]
    ui --> api["API<br/>FastAPI, async"]
    api --> pg[("Postgres<br/>identity, access rules,<br/>runs, audit")]
    api --> qd[("Qdrant<br/>dense + sparse")]
    api --> rd[("Redis")]
    worker["Worker<br/>Celery: ingestion"] --> pg & qd & rd
    api --> llm["Gemini<br/>generate, route, plan"]
    api & worker --> jina["Jina<br/>embed, rerank"]
    api -->|approved claims| erp["ERP"]
```

- **One package, several processes** (a modular monolith): API, worker, UI and a mock ERP.
- **Postgres decides who may read what.** Retrieval is filtered by the readable document ids
  before search; generated text is never post-filtered.
- **One agent graph with one validated routing decision.** Sensitive steps pause for a person,
  with the run checkpointed in Postgres.
- **The model proposes, code validates, a human approves.** Expense rules are deterministic and
  read from the written policy.

More: [docs/architecture.md](docs/architecture.md) (context, containers, ingestion, RAG pipeline,
agent graph, security layers, deployment) and [docs/api.md](docs/api.md) (roles, flows, examples).
The decisions behind each choice are in [docs/adr/](docs/adr/).

## Tech choices

| Area | Choice | Why (ADR) |
|---|---|---|
| API | FastAPI, async SQLAlchemy, Pydantic | typed boundaries; model output parsed like any input |
| Data | Postgres 16 (+ Alembic) | the authority for tenants and access ([0002](docs/adr/0002-tenant-isolation.md), [0012](docs/adr/0012-fail-closed-document-authorization.md)) |
| Vectors | Qdrant, named dense + sparse vectors | hybrid search with RRF in one store ([0005](docs/adr/0005-qdrant-layout.md), [0007](docs/adr/0007-hybrid-retrieval-sparse-and-fusion.md)) |
| Retrieval | Jina embeddings + Jina reranker (top 8 of 30) | the largest measured gain ([0020](docs/adr/0020-default-rag-pipeline-and-streaming.md)) |
| Generation | Gemini 3.5 Flash Lite, versioned prompts | a free-tier quota large enough for evaluation and demos; met the answer targets ([AMD-027](docs/plan-amendments.md)) |
| Agent | LangGraph with a Postgres checkpointer | pause for approval, resume later ([0010](docs/adr/0010-agent-graph-shape.md), [0011](docs/adr/0011-langgraph-postgres-checkpointer.md)) |
| Background work | Celery on Redis | ingestion, retries, dead letters ([0017](docs/adr/0017-celery-hosting.md)) |
| UI | server-rendered Jinja + htmx | sessions and tokens stay on the server; no SPA build |
| Observability | structured logs, Prometheus, Grafana | cost per request and per organization |

## Try it on your machine

The production images run the whole stack, including a mock ERP, on one host:

```
cp .env.prod.example .env.prod   # fill in the secrets and your Gemini and Jina keys
docker compose -f docker-compose.prod.yml --env-file .env.prod --profile demo up -d --build
```

The UI is on http://127.0.0.1:8200. Register an organization with `POST /api/v1/auth/register`
(API on port 8000), add departments and users, and upload documents; see
[Production images](#production-images-phase-10) below. To share it for a while, put a tunnel
in front of port 8200; the UI sets secure cookies, so serve it over HTTPS.

**Status:** Phases 0–9 complete (advanced RAG; a LangGraph agent with validated intent routing, audited tools, planned workflows, human approval of sensitive steps, Postgres checkpoints and conversation memory). Phase 5 (token lifecycle, permissions, rate limits, audit, guardrails and security test suites) is complete; see [docs/reports/security-report.md](docs/reports/security-report.md). Phase 6 (expense reimbursements from a chat message to the ERP, with deterministic policy rules, tiered human approval and idempotent submission; plus the web UI) is complete; see [ADR-0014](docs/adr/0014-llm-proposes-code-validates-human-approves.md). Phase 7 (golden set, LLM judge, agent evaluation, CI regression gate, coverage floors, load tests) is complete; see [docs/reports/evaluation-report.md](docs/reports/evaluation-report.md) and [docs/reports/load-report.md](docs/reports/load-report.md). Phase 8 (request-correlated, redacted logs; provider cost per request and per organization; Prometheus metrics with Grafana dashboards and alerts; optional Sentry) is complete; see the Observability section below. Phase 9 (timeouts, retries and circuit breakers; a tested degradation matrix; scope-safe caches; dead letters; backups with a verified restore drill; chaos scenarios) is complete; see [docs/reports/reliability-report.md](docs/reports/reliability-report.md). Phase 10 is prepared but not deployed: production images, CI with dependency and image scans, Terraform for Google Cloud, a gated staging-to-production pipeline and one-command rollback; see [docs/deployment.md](docs/deployment.md). The live cloud deployment (P10-06) is on hold: no billing account is available, so the stack is demonstrated on the production images locally. Phase 11 (finalization) adds [docs/architecture.md](docs/architecture.md), [docs/api.md](docs/api.md), the [cost report](docs/reports/cost-report.md), the [runbook](docs/runbook.md) and the [changelog](CHANGELOG.md). See [docs/execution-plan.md](docs/execution-plan.md) and [docs/project-plan.md](docs/project-plan.md).

## Repository layout

- `src/nexusai/` — backend package (API, RAG, agents, workflows, security, evaluation)
- `apps/` — web UI (FastAPI + htmx) and mock ERP service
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
Who can call which endpoint comes from the role → permission matrix (AMD-033). These routes need
`documents:write` (org_admin, dept_admin), and classification needs `documents:classify`
(org_admin). The table also shows each role's data scope. Request bodies other than uploads are
capped by `MAX_JSON_BODY_BYTES` (64 KiB; 413 `payload_too_large`).

## Production images (Phase 10)

One multi-stage Dockerfile, `infra/docker/Dockerfile`, builds four targets from the lockfile:
`api`, `worker`, `ui` and `mock-erp`. Each target runs as an unprivileged user (uid 10001) with
the code read-only; only the upload store (`/data/storage`) and `/tmp` are writable. Each has a
health check. The build context is an allowlist (`.dockerignore`), so `.env` files, data and
the venv cannot reach an image.

```
docker build -f infra/docker/Dockerfile --target api -t nexusai-api .
```

`docker-compose.prod.yml` runs the whole stack from those images on one host:

- the application containers have read-only filesystems, no Linux capabilities, and
  no-new-privileges;
- Postgres, Redis and Qdrant sit on an internal network with no published ports, and Redis
  and Qdrant need a password;
- migrations run once, and the API and worker start only after they succeed;
- the API and UI are published on 127.0.0.1 only.

```
cp .env.prod.example .env.prod   # fill in the required secrets
docker compose -f docker-compose.prod.yml --env-file .env.prod --profile demo up -d --build
```

Behind a reverse proxy or Cloud Run, set `TRUSTED_PROXY_HOPS` to the number of proxies that
append to `X-Forwarded-For`. The per-address sign-in limit is then counted per real caller;
forged entries further left are ignored. With 0, the default, the socket peer is used.

## Deploying to Google Cloud (Phase 10)

`infra/terraform` describes the whole deployment: Cloud Run for the API, UI and worker (a
worker pool), a migration job, Cloud SQL on a private IP, Redis and Qdrant on a small private
VM, Secret Manager, keyless GitHub access, and a budget alert. A merge to `main` deploys to
staging, smoke-tests the new revisions before they get traffic, and waits for approval before
production. `scripts/rollback_cloud.sh <env> <sha>` rolls back in seconds.

Nothing is deployed until the owner turns it on. Setup, releases, rollback, parking and costs:
[docs/deployment.md](docs/deployment.md). The decisions: ADR-0017 and ADR-0018.

Two settings matter on a public deployment:

- `POST /api/v1/departments` lets an org admin create departments, because seeding is refused
  in production;
- `REGISTRATION_ENABLED=false` closes self-service sign-up. The cloud deployment keeps it
  closed except while the owner creates the organizations.

## Reliability (Phase 9)

**Retries and circuit breakers.** Calls to Gemini, Jina (embeddings and reranker), Qdrant and the
ERP go through `nexusai.resilience`:
- Each call has a timeout.
- Transient failures (timeouts, connection errors, 429, 5xx) are retried with jittered backoff,
  up to `DEPENDENCY_RETRY_ATTEMPTS` tries (default 2). A 4xx is not retried.
- After `CIRCUIT_FAILURE_THRESHOLD` consecutive transient failures (default 5), that
  dependency's breaker opens: calls fail at once instead of waiting out timeouts. After
  `CIRCUIT_RESET_SECONDS` (default 30) one probe call decides whether it closes again.

Breaker state is the `nexusai_circuit_state` metric, on the API health dashboard, with the
`NexusCircuitOpen` alert.

The ERP is the exception to in-call retries: the reimbursement workflow already retries
durably (`submission_retrying`, attempts counted in Postgres). So each ERP call is made once.
While the ERP breaker is open, a submission does not wait inside the request: the claim is
parked in `submission_retrying` (outcome `deferred`), and the recovery sweep carries it on. The
sweep runs every 5 minutes and picks up claims untouched for 10.

**Degradation matrix.** What a user gets when a dependency is down:

| Down | Behaviour |
|---|---|
| Reranker | The answer uses plain hybrid order. |
| Sparse search | Retrieval uses dense vectors alone. Not when Qdrant itself is unreachable, and never after a scope violation. |
| Model (Gemini) | `status: "passages"`: up to three of the most relevant excerpts, with a notice. Excerpts pass the same output screen as answers; chunks flagged as prompt injection are left out. |
| Redis | The rate limiter follows D9 (reads and chat go on; uploads and submissions get 503); caches are bypassed. |
| Qdrant | 503 "search index is temporarily unavailable"; readiness reports 503 so the instance leaves rotation. |
| ERP | The claim waits in `submission_retrying`. |

`make chaos` checks the matrix with each dependency made unreachable at the socket, both
refused and black-holed (accepts, never answers). The real client takes its production path,
and each request must finish within a bound. Results are in `docs/reports/reliability-report.md`.

Each fallback increments `nexusai_degraded_total{component}` (RAG dashboard). Agents treat
`passages` as "temporarily unavailable", since they need the model anyway. The evaluation
scores it as an error.

**Caches** (ADR-0016). Both live in Redis, so every API process shares them:
- Query embeddings, keyed by a hash of the content: 7 days.
- Retrieval results, keyed by organization, a hash of the readable document set, the query and
  the pipeline settings: 5 minutes. Colleagues with identical permissions share entries; a
  different scope never does.

Every write to the search index invalidates cached retrievals. A result ranked without the
reranker is not cached. Answers themselves are never cached. With Redis down, the caches are
bypassed. Settings: `CACHE_ENABLED`, `EMBEDDING_CACHE_TTL_SECONDS`,
`RETRIEVAL_CACHE_TTL_SECONDS`. The hit ratio is on the RAG dashboard.

**Backups.** `make backup` writes a Postgres dump and Qdrant snapshots with a verified manifest.
`make restore-drill` restores them into scratch names, checks every table count, point count and
that every current version is searchable, then cleans up. Restores never overwrite: see
`docs/runbooks/backup-restore.md` for the recovery steps and the drill record.

**Readiness.** `/health/ready` gives 503 only when a critical dependency fails: Postgres or
Qdrant. With Redis down it returns 200 with `"status": "degraded"`, because the degradation
matrix covers Redis. Failing readiness on Redis would take every instance out of rotation at once.
Each check has its own timeout (`HEALTH_CHECK_TIMEOUT_SECONDS`).

**Statement timeout.** Every Postgres connection sets `statement_timeout` to
`DB_STATEMENT_TIMEOUT_MS` (default 15000; 0 turns it off). A runaway query is cancelled instead
of holding a pooled connection and its locks. Plans for the hot queries, with notes on the ones
that grow with an organization's size, are in `docs/reports/query-plans.md`.

**Dead letters.** An ingestion job that fails for good (attempts used up, or a permanent error)
is recorded in `failed_tasks` in the same transaction. An org admin lists them with
`GET /api/v1/failed-tasks` (`?status=dead|closed`) and replays one with
`POST /api/v1/failed-tasks/{id}/replay`. The replay requeues the job with a fresh attempt budget,
like the per-document retry, and is audited.

A dead letter is closed, never deleted. Its `resolution` says how: `replayed`; `retried` (the
per-document retry, or the job was requeued another way); `superseded` (a newer version of the
document exists, so a replay would make the old version current again and is refused with 409);
or `document_deleted`. Only open rows count in `nexusai_failed_tasks_dead`, on the workers
dashboard.

No Celery task runs unbounded. An ingestion attempt is limited to
`INGESTION_TASK_SOFT_TIME_LIMIT_SECONDS` (default 900), with a hard kill 60 s later. A killed
attempt stops renewing its lease, so the next one is scheduled. Other tasks: 120 s soft, 150 s
hard. Other task failures are logged with the task name and error type.

On the answer path the question embedding uses the request timeout (`LLM_TIMEOUT_SECONDS`),
not ingestion's 45 s and four retries, and Qdrant queries time out after
`QDRANT_TIMEOUT_SECONDS` (default 5).

## Observability (Phase 8)

**Logs.** One JSON line per event (`LOG_JSON=false` for plain text), from the API and the Celery
workers alike. Every line has `request_id` (also returned as `X-Request-ID`), `org_id`, `user_id`,
`conversation_id` and `run_id`, null until known, so a chat request or agent run can be followed
with one filter. A redaction filter on the handler rewrites secrets (credentials in URLs, bearer
tokens, JWTs, API keys, `password=` pairs) and PII (the guardrail patterns: emails, cards, IBANs,
national ids, phones) in messages, extras and tracebacks before anything is written.

**Cost.** Every Gemini completion and Jina embedding or rerank call is stored in `llm_usage` with
its tokens, cost and the ids of the request, conversation and run that caused it. That covers
HTTP requests and ingestion jobs; scripts and the evaluation CLI record nothing. The request's
log line also carries `provider_calls`, `input_tokens`, `output_tokens` and `cost_usd`.
`GET /api/v1/usage/cost?since=&until=` (org admins, `usage:read`) sums the organization's cost
by model and by day; the default range is the last 30 days. Prices live in the versioned table
`src/nexusai/observability/prices.py`: a price change adds a version, and stored rows keep the
version they were priced with. A model missing from the table is counted as unpriced, never as
free. Gemini thinking tokens are billed as output.

**Metrics.** `GET /metrics` serves the Prometheus format. It covers:
- request counts and latency by route template and status class;
- time per answer stage (rewrite, retrieve, rerank, generate, verify) and answer outcomes;
- agent run time and final status;
- provider calls, tokens and cost;
- security events by type and severity;
- the Celery queue depth and ingestion jobs by status, including failures in the last 15 minutes.

The API reads the worker figures from Redis and Postgres every `WORKER_GAUGES_INTERVAL_SECONDS`.
Set `METRICS_TOKEN` to require `Authorization: Bearer <token>` on scrapes; without it, keep
`/metrics` on the internal network. Labels never carry org or user ids. Metrics are per process,
so run one API process per container.

**Dashboards and alerts.** `make obs-up` starts Prometheus (http://localhost:9090) and Grafana
(http://localhost:3000, user `admin`, password `GRAFANA_ADMIN_PASSWORD`, default
`nexus-dev-only`). This is the compose profile `observability`; both UIs are bound to localhost.
Prometheus runs in Docker and scrapes the API on the host, so start the API with
`make run HOST=0.0.0.0`. It also scrapes the load-test stack on :8300.

Everything is provisioned from `infra/observability/`: the datasource and four dashboards (API
health, RAG, agents and cost, workers and security) under `grafana/`, and nine alert rules in
`prometheus/alerts.yml`:
- API down, p95 above 5 s, 5xx above 5%;
- queue backlog or unreadable queue, ingestion failures, stale worker gauges;
- cost spike, repeated high-severity security events.

Firing alerts show on Prometheus's Alerts page; no Alertmanager is configured. A unit test checks
that every dashboard query and alert uses a metric the application exports.

Checked on 2026-12-21 with the load stack on :8000: a Locust run filled every panel of the four
dashboards, and stopping the API fired `NexusApiDown` after a minute.

**Daily token caps.** To keep free-tier credit from draining, each provider has a daily token cap:
`GEMINI_DAILY_TOKEN_CAP` and `JINA_DAILY_TOKEN_CAP`, default 500,000 each, counted per UTC day
in Redis and shared by the API, the workers and the evaluation CLIs (0 = no cap). Once a cap is
reached, the provider is not called until 00:00 UTC: past the Gemini cap questions get the
relevant passages instead of an answer (see the degradation matrix), past the Jina cap they get
"temporarily unavailable", and ingestion jobs fail without retrying.

Measured on the dev corpus (2,983 chunks), a full re-index is about 160k Jina tokens. A question
is about 2k Jina tokens (query embedding plus reranking 30 short chunks) and 2–3k Gemini tokens,
so the defaults allow about 200 questions a day. Raise the Gemini cap before a full evaluation
run, which also calls the judge.

**Error tracking.** Set `SENTRY_DSN` to send unhandled errors from the API and the Celery
workers to Sentry. Without it, nothing is started. Events carry the environment, the release
(`SENTRY_RELEASE`, default `nexusai@<version>`) and the component, plus the request, org, user,
conversation and run ids as tags, which lead to the matching log lines.

The SDK's own collection of user info, cookies, request bodies, query strings, model inputs and
outputs, query values and local variables is turned off. Every event then passes the same
redaction as the logs. There is no tracing; latency is in Prometheus.

## Evaluation (Phase 7)

```
python -m nexusai.evaluation.cli run --label baseline                 # plan only: what would be sent
python -m nexusai.evaluation.cli run --label baseline --yes --compare-to latest
python -m nexusai.evaluation.cli compare <base-run-id> <new-run-id>
```

`run` answers every item of `eval/datasets/golden_v1.jsonl` (92 items, eight categories) through the
production answer pipeline, as an ordinary employee of the item's organization with no document
grants (created on first use as `evaluation-employee@<slug>.nexusai.invalid`; it cannot sign in). It
scores behaviour (answer or abstain), retrieval (P@5, R@5, MRR, NDCG@10), citations, superseded-version
use and restricted-document leaks, stores everything in `eval_runs`/`eval_results` with the git SHA,
models, configuration and prompt hashes, and writes `eval/reports/run-<date>-<label>-<id>.md`. It
needs `GEMINI_API_KEY` and `JINA_API_KEY` and makes paid calls, so without `--yes` it only prints
the plan.
A run in which any item errors (a provider or Qdrant unreachable) still writes its report but exits 1,
so an incomplete measurement does not pass as one.

`--judge` also grades answered items for faithfulness and correctness with an LLM judge
(`EVAL_JUDGE_MODEL`, prompt `prompts/answer_judge/v1.md`, ADR-0015). `calibrate-judge --yes` checks
the judge against 30 hand-labelled answers. On the free tier, pass `--llm-interval 4 --llm-retries 3`.

`agent-run --label <name> --yes` runs the 30 agent tasks of `eval/datasets/agent_tasks_v1.jsonl`
through the production agent. Each task is sent by an evaluation employee in the organization's
Finance department; when a task expects an approval, an evaluation approver decides it. Each task is
scored on route, intent, tool sequence, final status and the final state of the reimbursement
request, with task success when all of them hold. Claims go to an in-memory ERP. Runs and reports
use the same tables and report format as `run`, and `--compare-to latest` only compares runs of the
same dataset.

**Regression gate (CI, no keys).** `python -m nexusai.evaluation.cli gate` chunks the repository corpus
with the production pipeline, embeds it with a deterministic hashing embedder, searches it with the
production hybrid retriever under the evaluation employee's scope, and checks the golden questions
against the floors in `eval/ci_gate.json`. It takes about 20 seconds. Any chunk returned from outside
the scope, or an expected section that is no longer chunked, fails it outright. Its scores track
regressions only; they are not a quality measurement. The manual **Full evaluation** workflow
(`.github/workflows/full-eval.yml`) runs the live answer and agent evaluations once the
`GEMINI_API_KEY` and `JINA_API_KEY` repository secrets are set.

## Load testing (Phase 7)

`tests/load/` holds Locust scenarios (login, ask, file an expense, approve, upload) and a load
stack. The stack is the real API and database, with a scripted model, a synthetic retriever and
an in-memory ERP; optional delays stand in for provider latency. The steps, results and the
event-loop and connection-pool fixes the runs led to are in `docs/reports/load-report.md`.

## Web UI (Phase 6)
`make ui` starts the web UI on :8200 (`apps/ui`, FastAPI + Jinja2 + HTMX). It calls the API at
`UI_API_BASE_URL`, so start the API first. Pages: Ask (answers stream their stages, then the verified
answer with sources), Expenses (file a claim with its receipt, follow it live, retry a failed
submission), Approvals (managers and admins), Documents (`dept_admin`, `org_admin`: list and upload).
The browser holds only an HttpOnly, SameSite=Strict session cookie. API tokens stay on the UI server,
every form carries a CSRF token, and the Content-Security-Policy allows no inline script. Set
`UI_COOKIE_SECURE=true` behind HTTPS (required when `UI_ENV=prod`). Sessions live in the UI
process's memory, so run one UI process.

## Mock ERP (Phase 6)
`make erp` starts a stand-in ERP on :8100 (`apps/mock_erp`). Approved reimbursements are submitted
to it. Every call needs `X-API-Key` (`MOCK_ERP_API_KEYS`); a create also needs an
`Idempotency-Key`, and repeating a key returns the first record instead of creating another.
`MOCK_ERP_FAILURE_RATE` fails requests before anything is stored, and `MOCK_ERP_LOST_RESPONSE_RATE`
stores the record and then loses the reply. These are the two cases a caller must survive.
`POST /_control` changes them at runtime.

## Agent API (Phase 4)

| Endpoint | Who | Purpose |
|----------|-----|---------|
| `POST /api/v1/agent/runs` | any member | Run the agent on a message (optionally `conversation_id`). Returns the finished run, or one paused for approval. |
| `GET /api/v1/agent/runs/{id}` | the owner; approvers once it has an approval | The run, its reply, citations and approvals. |
| `GET /api/v1/agent/runs/{id}/events` | same as above | SSE: one `step` event per executed node, then a `run` event. |
| `GET /api/v1/approvals` | managers (own department), org_admin | Pending approvals the caller may decide. |
| `POST /api/v1/approvals/{id}/decision` | same as above, never the requester | `approve` or `reject`; resumes the run. 409 if already decided. |

Needs `GEMINI_API_KEY` (and the answer pipeline's settings); otherwise 503. Paused runs are kept by
the LangGraph Postgres checkpointer and survive restarts. Design: ADR-0010, ADR-0011.

## Expense reimbursements (Phase 6)

Ask the agent to file an expense, ideally with the receipt attached:

| Endpoint | Who | Purpose |
|----------|-----|---------|
| `POST /api/v1/agent/runs/with-receipt` | `workflow:start` | Multipart: `message`, `file` (PDF/TXT receipt), optional `conversation_id`. |
| `GET /api/v1/reimbursements` | `workflow:start` | Your own requests, newest first. |
| `GET /api/v1/reimbursements/{id}` | the requester; its approvers | One request with its rule results and ERP reference. |
| `POST /api/v1/reimbursements/{id}/resume` | the requester; its approvers | Retry a `failed` ERP submission (409 otherwise). |

The model only extracts the claim, and only values the employee wrote (or the receipt shows)
are kept. The rules engine (policy limits, per diem, 45/60-day window, receipt threshold,
duplicates) decides whether it may go ahead and who approves it: AcmeBank up to $750 a manager,
up to $3,000 the head of department (`dept_admin`), above that an `org_admin`; TelcoCo $1,500 /
$7,500. After approval it is submitted to the ERP (`ERP_BASE_URL`, `ERP_API_KEY`) with an
idempotency key fixed at creation, retried `ERP_MAX_ATTEMPTS` times, and parked as `failed` for
manual resume; it is never submitted twice. Approvals expire after `APPROVAL_TTL_HOURS` (the
worker's beat sweeps them every 5 minutes). A submission whose worker died is carried on by a
second sweep once it has been untouched for `ERP_STALLED_AFTER_MINUTES`.

## API (Phase 1)

| Endpoint | Purpose |
|----------|---------|
| `POST /api/v1/auth/register` | Create an organization + its first `org_admin` |
| `POST /api/v1/auth/token` | OAuth2 password login → short-lived JWT (`sub`, `org_id`, `jti`) + opaque refresh token |
| `POST /api/v1/auth/refresh` | Rotate the refresh token; reusing a spent one revokes its whole family |
| `POST /api/v1/auth/logout` | Revoke the access token (Redis, by `jti`) and optionally the refresh family |
| `GET /api/v1/auth/me` | Current user |
| `GET /api/v1/users` | Paginated users of the caller's org (`users:read`: `org_admin`, `auditor`) |
| `POST /api/v1/users` | Add a user to the caller's org (`users:manage`: `org_admin`) |
| `GET /api/v1/audit-logs` | The org's append-only audit log, newest first, filterable (`audit:read`: `org_admin`, `auditor`) |
| `GET /api/v1/security-events` | Refused inputs, PII redactions, withheld replies and limiter outages for the org (`audit:read`) |
| `GET /health/live`, `GET /health/ready` | Liveness / readiness (Postgres, Qdrant critical; Redis degrades) |


## Phase 2 document ingestion

Uploads are stored locally and create a Postgres `document_versions` row plus an
`ingestion_jobs` row. Start the API and the Celery worker (with its periodic dispatcher):

```bash
uv lock
uv sync
make up
make migrate
make seed
make seed-docs
# In one terminal
make run
# In another terminal
make worker
```

Configure `JINA_API_KEY` before ingesting. The default embedding configuration is
`jina-embeddings-v3`, 1024 dimensions, using the `retrieval.passage` task. Qdrant creates
a `nexusai_documents` collection with dense cosine vectors and a reserved sparse vector
for Phase 3. A collection marker pins the embedding model and dimension; a mismatch is rejected.
Re-indexing with a different embedding model or dimension requires a new collection and a
controlled re-index; do not silently change these settings on an existing collection.

`make seed-docs` loads the 100 manifest-backed synthetic files and queues one ingestion job per
document. It is idempotent by manifest document ID. `eval/datasets/golden_v0.jsonl` contains
40 source-labelled answerable, unanswerable, version-conflict, authorization, and prompt-injection
checks. Restricted documents are not granted to roles by guessing from free-text audience
descriptions; they remain inaccessible until explicit ACL grants are added.

The worker claims jobs with a Postgres lease, writes deterministic Qdrant point IDs, and
periodically recovers queued or expired-lease jobs. The Make target uses Celery's `solo` pool
for a simple Windows-compatible local worker; use a production worker pool and a separate Beat
process when deploying on Linux. Re-uploading identical active content to the same document
does not create another version. Check `GET /api/v1/documents/{id}/status`,
retry failed work with `POST /api/v1/documents/{id}/retry`, and re-index with
`POST /api/v1/documents/{id}/reindex`. `DELETE /api/v1/documents/{id}` removes its vectors,
metadata, and stored file.

Document access grants remain authoritative in Postgres. Qdrant does not receive ACL role or
user grants; future retrieval must resolve readable document IDs before querying the vector
collection (ADR-0012).
