# Reliability report (Phase 9)

Date: 2026-12-21. Branch `phase-9-reliability`, tickets P9-01 to P9-07.

**Exit criterion: met.** The chaos scenarios behave as the degradation matrix says, for every
dependency in the plan and for both failure modes (refused, black-holed). The restore drill is
documented in `docs/runbooks/backup-restore.md` and passed.

## What Phase 9 added

| Ticket | Change |
|---|---|
| P9-01 | `nexusai.resilience`: per-call timeouts, jittered retry of transient errors only, a circuit breaker per dependency (Gemini, Jina embed and rerank, Qdrant, ERP, Redis cache). `nexusai_circuit_state`, alert `NexusCircuitOpen`. |
| P9-02 | Degradation matrix: reranker down → hybrid order; sparse down → dense; model down → passages with a notice; Redis down → caches bypassed, limiter per D9; ERP down → `submission_retrying`. `nexusai_degraded_total`. |
| P9-03 | Query-embedding cache (content hash) and retrieval cache keyed by org, permission-scope hash and index generation (ADR-0016). |
| P9-04 | Dead letters: an ingestion job that fails for good is recorded in `failed_tasks`. Org admins list and replay them (`tasks:manage`, migration 0013). Every Celery task has a time limit. |
| P9-05 | Readiness: Postgres and Qdrant critical, Redis "degraded". Postgres `statement_timeout`. Hot-query plans in `docs/reports/query-plans.md`. |
| P9-06 | `scripts/backup.sh`, `scripts/restore.sh` (new names only, verified), the restore drill. |
| P9-07 | Chaos scenarios (`make chaos`), a fix for one gap they found, and this report. |

## Chaos scenarios

`make chaos` runs 13 scenarios: `tests/api/test_chaos.py` and `tests/workflows/test_erp_chaos.py`.
Each dependency is made unreachable at the socket in two ways:

- **refused**: nothing listens, like a stopped container;
- **black-holed**: the socket accepts and never answers, like a hung server or a partition.

The real client for that dependency is used, so the failure takes the production path through
its timeout, retries, breaker and error mapping. The other dependencies are the usual test fakes:
no real provider is called. The suite uses 0.5 s client timeouts and a breaker that opens on the
first failure so that it runs in seconds. Latency with the production defaults is covered under
"Latency with production defaults" below.

| Dependency down | The matrix says | Observed: refused | Observed: black-holed |
|---|---|---|---|
| Qdrant | 503, plain message; then fail fast | 503; breaker opens; next request 503 with no network wait. 0.13 s | the same. 1.19 s (one 1 s timeout) |
| Model (Gemini) | passages with a notice | `passages`, excerpt correct; breaker opens; next request `passages` with no model call. 0.12 s | the same. 0.67 s |
| Model recovers | used again | after the reset, one probe goes through, the answer is `answered`, breaker closes. 0.12 s | not run (recovery is the same path) |
| Reranker (Jina) | hybrid order | `answered`. 0.11 s | `answered`. 1.11 s |
| Redis | chat up (fail open, security event); uploads 503; caches bypassed | answer 200 `answered`; upload 503; readiness 200 `degraded`; `fail_open` security event recorded. 0.11 s | the same. 4.18 s for answer + upload + readiness (2 s of it is the readiness probe's own timeout) |
| ERP, then back | waits in `submission_retrying`, then submitted once | status `submission_retrying` while down; one ERP record after. 0.06 s | the same. 0.59 s |
| ERP, gone for good | ends `failed` after the policy's attempts | `failed` after 3 attempts, 2 waits. 0.06 s | the same. 1.62 s |

Every request finished within its bound (5 s per request, 15 s for the Redis trio). No reply
contained the dependency's address.

### What the chaos runs found, and the fix

**The API's Redis clients for the rate limiter and the revocation list had no timeout.** With
Redis refusing connections, behaviour was already correct and fast. With Redis black-holed, it
was correct but slow: the three requests took 17.6 s, because every Redis call waited far past
any useful time before D9's fail-open or fail-closed applied. Both clients now use
`REDIS_TIMEOUT_SECONDS` (default 0.5 s) as their connect and read timeout, as the caches already
did. Measured after the fix: 4.18 s, most of it the readiness probe's 2 s timeout.

The runs also showed that `create_app` re-applies the configured breaker thresholds. A test that
sets its own thresholds must do so after building the app. This was a test-setup detail, not a
product defect.

## Latency with production defaults

The chaos suite shortens timeouts. With the defaults, the worst-case wait before a fallback,
while the breaker is still closed, is:

| Dependency | Timeout | Attempts | Until the fallback | After the breaker opens (5 failures) |
|---|---|---|---|---|
| Qdrant | 5 s (`QDRANT_TIMEOUT_SECONDS`) | 2 | about 10–12 s, then 503 | immediate 503 for 30 s, then one probe |
| Gemini | 20 s (`LLM_TIMEOUT_SECONDS`) | 2 | **about 40–42 s**, then passages | immediate passages |
| Jina rerank | 20 s (`LLM_TIMEOUT_SECONDS`) | 2 | **about 40–42 s**, then hybrid order | immediate hybrid order |
| Redis | 0.5 s (`REDIS_TIMEOUT_SECONDS`) | 1 | about 0.5 s per call | the cache breaker skips the cache |
| ERP | 10 s (`ERP_TIMEOUT_SECONDS`) | 1 per workflow attempt | up to 10 s per attempt inside the approval or resume request | the claim is parked (`deferred`) at once; the recovery sweep resumes it |

**Recommendation (owner decision).** A refused or erroring model is handled in well under a
second. A *hung* model or reranker makes the first two or three users wait about 40 s each
before the breaker opens. Two cheap options, either or both:

- Lower `LLM_TIMEOUT_SECONDS` for the API, for example to 8 s. Gemini Flash-Lite answers in
  1–3 s here.
- Do not retry a timeout on the interactive path: retry only connection errors, 429 and 5xx.

Neither was changed in this phase. Both trade a little tolerance of slow responses for a
shorter worst case.

## Other measures

| Measure | Where |
|---|---|
| Readiness | `/health/ready`: Postgres and Qdrant critical (503); Redis `degraded` (200); 2 s per check. |
| Statement timeout | 15 s on every Postgres connection; a runaway query is cancelled. |
| Hot queries | All index-driven, ≤ 15 ms at 5,000 documents per organization; notes on what grows: `docs/reports/query-plans.md`. |
| Task limits | Ingestion 900 s soft / 960 s hard; other tasks 120 / 150 s. |
| Dead letters | `failed_tasks`, replay by org admins, `nexusai_failed_tasks_dead` on the workers dashboard. |
| Backup / restore | Drill on the dev stack: backup 4 s, restore and verify 6 s, every check ok. |

## Not covered, and known limits

- **Postgres down** is not a chaos scenario. It is critical by design: readiness reports 503
  and requests fail. A *hung* Postgres holds each request for up to the pool timeout (30 s,
  `DB_POOL_TIMEOUT_SECONDS`) or the statement timeout (15 s).
- **Query embeddings (Jina) down** at question time are not in the matrix. The embedding is
  computed inside the retriever, so a new question gets the same 503 as a retrieval outage. A
  question asked before still works: its embedding is cached for 7 days and its retrieval for 5
  minutes.
- **Combined outages** (for example Redis and the model at once) are not scripted.
- **Breaker state is per process.** Each API instance and worker learns an outage on its own,
  so a fleet sees roughly 5 failures per process before everything fails fast.
- **Network faults beyond refused and black-holed** (packet loss, high latency, partial
  responses) are not simulated. The black hole covers the worst of them, a call that never
  returns.
- The restore drill ran at development volume. Re-measure restore time at production volume
  before quoting a recovery time objective.

## Master-plan items outside the Phase 9 tickets

The master plan (`docs/project-plan.md`, Phase 9) lists more than the execution plan ticketed.
The tickets are the binding scope. For the record:

- **Cut by AMD-025:**
  - the full chaos matrix (Postgres and worker outages, chaos during a Locust run); kept:
    Qdrant, LLM, Redis, ERP down;
  - the multi-replica scaling test.
- **Not ticketed:**
  - Gemini-to-second-provider failover. P9-02 specifies passages with a notice when the model
    is down, and that is what is built.
  - The "Celery workers down" row. Uploads are already queued in Postgres and the status shows
    `queued` until a worker runs, by the Phase 2 design; there is no new behaviour to add.
  - A separate before/after performance report. The P7-07 load report and the query plans
    cover performance.
- **Already done earlier:** idempotency keys on calls to external systems (the ERP submission,
  Phase 6, P6-02).
- **Hardening candidate still open:** a database trigger that makes `audit_logs` append-only
  against raw SQL (AMD-035). The ORM guard is in place; no ticket has carried a migration for it.
