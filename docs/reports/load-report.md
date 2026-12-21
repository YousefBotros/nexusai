# Load report (P7-07)

**Date:** 2026-12-21  **Branch:** `phase-7-eval`  **Tool:** Locust 2.48.0

## Summary

The first runs found a defect that a real deployment would have hit on day one. With a model
that takes 800 ms to answer, the API managed **1.7 requests per second** at 50 users: median
answer 24 s, median login 7 s, and 8% of requests failed with database pool timeouts. The
provider clients are synchronous HTTP, and the answer service and the agent called them on the
event loop. While one model call was in flight, every other request on the process waited. On
top of that, requests kept a pooled connection idle in a transaction while they waited.

After the fix (commit `9a3f65c`), the same load runs with **0 failures at 17.9 req/s**, and the
median answer is 1.0 s, which is the simulated provider time itself. At 150 users the stack
serves **36 req/s with 0 failures**, and the median answer is 1.5 s.

| Run | Code | Users | Provider latency | Requests | Failures | Req/s | Ask p50 / p95 | File expense p50 / p95 | Login p50 / p95 |
|---|---|---|---|---|---|---|---|---|---|
| A0 | before fix | 50 | none | 2,321 | 0 | 26.0 | 36 / 110 ms | 130 / 420 ms | 100 / 660 ms |
| **B0** | **before fix** | **50** | **800 ms model, 150 ms search** | **155** | **12 (8%)** | **1.7** | **24 / 33 s** | **41 / 42 s** | **7.2 / 25 s** |
| B1 | provider calls off the loop only | 50 | same | 193 | 40 (21%) | 2.2 | 7.2 / 30 s | 37 / 80 s | 0.65 / 30 s |
| B2 | + answer releases its connection, 64 provider threads | 50 | same | 1,599 | 0 | 17.9 | 1.0 / 1.1 s | 2.6 / 2.9 s | 110 / 650 ms |
| C1 | B2 only (identity and login still hold a connection) | 150 | same | 1,387 | 1,220 (88%) | 15.5\* | timeouts | timeouts | 30 s |
| **C2** | **all fixes** | **150** | **same** | **3,218** | **0** | **36.0** | **1.5 / 2.1 s** | **4.3 / 6.1 s** | **570 ms / 1.6 s** |
| A1 | all fixes | 50 | none | 2,306 | 0 | 25.8 | 50 / 140 ms | 140 / 320 ms | 110 / 640 ms |

\* Most of C1's "requests" were fast 401s from users whose login had timed out.

Every run lasted 90 s, with users added at 10 per second. A and B throughput is set by the
simulated users' think time (1–3 s between actions), not by the server.

## What was tested

**Real:** the FastAPI app and middleware, JWT issue and verification, the revocation check
(Redis), Argon2 password verification, roles read from Postgres on every request, input and
output guardrails, scope resolution (ADR-0012), the answer pipeline's orchestration and citation
verification, conversation storage, the agent graph with its step records, the reimbursement
intake (extraction parsing, rules engine, approval card), the approval decision and resume,
document upload (storage, checks, ingestion job), and Postgres 16 with the default pool
(10 + 10 overflow).

**Replaced** (`tests/load/stack.py`):
- **The model** is `ScriptedModel`, which returns valid JSON for each prompt. An optional blocking
  delay stands in for the network call, as the real client blocks.
- **The retriever** is `SyntheticRetriever`, which returns chunks for documents in the caller's
  scope, with an optional delay for the Jina embedding and the vector search.
- **The ERP** is the in-memory evaluation ERP.

**Rate limiting was off** (`RATE_LIMIT_ENABLED=false`). All simulated users share one client
address and one organization, so the per-org and per-IP budgets (P5-04) would have answered most
requests with 429. That would measure the limiter, which has its own tests, rather than the
stack's capacity.

**Setup:** one uvicorn process on a 12-CPU, 11 GB WSL2 machine; Postgres 16 and Redis in Docker
on the same machine. Each run started from a freshly seeded scratch database (`nexusai_load`:
AcmeBank, Finance, 60 or 160 employees, one approver, 20 readable documents). The dev database
was not touched.

## Scenarios (`tests/load/locustfile.py`)

| User | Share | Action | Weight | Checks |
|---|---|---|---|---|
| Employee | 20 of 21 | ask a policy question (`POST /answers`) | 12 | 200 and `status = answered` |
| | | file a travel meal under the receipt threshold (`POST /agent/runs`) | 3 | 201 and `status = awaiting_approval` |
| | | sign in again (`POST /auth/token`) | 1 | 200 |
| Approver | 1 | list pending approvals and approve up to 5 | 6 | |
| | | upload a text document (`POST /documents`) | 1 | |

Each employee signs in once at start. The expense amount changes on every filing, because the
rules engine rejects an identical claim (same date, category and amount) as a duplicate. The
first run counted those rejections as failures until the scenario was corrected.

## What was wrong, and the fix

1. **Provider calls on the event loop.** The Gemini and Jina clients use synchronous `httpx`.
   `AnswerService.answer`, the intent classifier, the query rewriter, the workflow planner and the
   conversation summariser called them directly from async code. Only the Phase 6 expense
   extraction used `asyncio.to_thread`. Every model call therefore stopped the whole process for
   its duration (run B0). All of them now run in worker threads. Stage callbacks for the
   streaming endpoint are marshalled back to the loop, because the SSE queue is not thread-safe.
   A test fails if any model or retriever call runs on the event loop.
2. **Too few threads.** `asyncio.to_thread` uses the loop's default executor, which has CPU
   count + 4 threads: 6 on a 2-CPU container, so 6 provider calls in flight for the whole
   process. The executor is now sized by `PROVIDER_CALL_THREADS` (default 64).
3. **Connections held through slow work.** The request session's first read opens a transaction,
   and the transaction kept its pooled connection until the response. The holders were:
   - every authenticated request, which reads identity and roles;
   - the agent endpoint, whose run then works in its own sessions;
   - login, during Argon2 verification;
   - the answer service, during the provider calls.

   With 20 connections, the pool capped the process at about 20 slow requests in flight. Run B1
   shows the effect at 50 users and run C1 at 150 users. `release_connection(session)` ends a
   read-only transaction at those four points. Unflushed changes keep the transaction open, and
   loaded objects stay usable (`expire_on_commit=False`).

The fix costs about 14 ms more median per answer when the providers answer instantly (A0 against
A1): one thread hop per provider phase and one extra commit per request.

## Remaining limits

- **Provider quotas set the real ceiling.** Gemini's free tier allows a few requests per minute,
  and an answer makes one to three model calls. Any multi-user deployment needs paid quota
  before any of the numbers above matter.
- **The pending-approvals list is not paginated.** At 150 users the approver fell behind, the
  backlog grew to several hundred pending requests, and `GET /approvals` reached a p95 of 7.3 s.
  It should page like the other list endpoints. This is recorded as a follow-up, not fixed here.
- **Answers queue a little at 150 users.** The median answer was 1.5 s against 0.95 s of provider
  time, with one process and 20 connections. More processes (`--workers`) or a larger pool are
  the next levers. Neither was needed to keep failures at zero.
- **Not measured:** real Jina, Gemini and Qdrant latency and their variance, ingestion throughput
  (the Celery worker was not running), the SSE endpoints, and multi-process or multi-host
  deployment.

## Reproduce

```
docker compose exec -T postgres psql -U nexus -d nexusai -c "create database nexusai_load"
export DATABASE_URL=postgresql+asyncpg://nexus:nexus@localhost:5432/nexusai_load
uv run alembic upgrade head && uv run python -m tests.load.seed --employees 160
RATE_LIMIT_ENABLED=false LOAD_MODEL_LATENCY_MS=800 LOAD_SEARCH_LATENCY_MS=150 \
  uv run uvicorn tests.load.stack:create_load_app --factory --port 8300
uv run locust -f tests/load/locustfile.py --host http://localhost:8300 \
  --headless -u 150 -r 10 -t 90s
```

To repeat a run, drop and recreate the database first. Expense amounts repeat from run to run,
and the rules reject a repeated claim as a duplicate.
