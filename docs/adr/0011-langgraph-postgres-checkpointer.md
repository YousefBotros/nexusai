# ADR-0011: LangGraph Postgres checkpointer for agent runs

- **Status:** Accepted
- **Phase:** 4
- **Date:** 2026-12-21
- **Plan reference:** P4-01 (#12), P4-06 (#17); ADR backlog item #11 (checkpointer); D1

## Context
A workflow run can pause for a human approval and resume hours later, possibly in a different
process after a deploy or a crash (Phase 4 exit criterion). Run state must therefore be durable
outside the process. The app already depends on Postgres. LangGraph ships an async Postgres
checkpointer (`langgraph-checkpoint-postgres`, which uses `psycopg`), and D1 approved it.

## Options considered
1. **In-memory saver.** Loses paused runs on restart, which fails the exit criterion.
2. **Redis.** Already running, but used as a cache and broker with no durability promise.
3. **Postgres checkpointer (chosen).** Durable, transactional, and in the same backup as the rest
   of the data.

## Decision
1. **Storage.** `AsyncPostgresSaver` uses the application database. Its connection string comes
   from `DATABASE_URL`, with the SQLAlchemy driver prefix removed (`postgresql+asyncpg://` becomes
   `postgresql://`), so there is one configuration source.
2. **Schema ownership.** The checkpointer creates and migrates its own tables (`checkpoints`,
   `checkpoint_blobs`, `checkpoint_writes`, `checkpoint_migrations`) through its idempotent
   `setup()`. That runs once at startup and in the test fixtures. These tables are excluded from
   Alembic autogenerate. Our own tables for runs, steps and approvals (`workflow_runs`,
   `workflow_steps`, `approvals`) are normal Alembic migrations with `org_id`.
3. **Thread identity and tenancy.** A run's thread id is its `workflow_runs.id`. The checkpointer
   has no tenant concept, so it is never addressed directly from the API. Every read, resume or
   approval first loads the `workflow_runs` row through the tenant repository (org-scoped). A run
   that isn't yours returns 404 before any checkpoint is touched.
4. **Human in the loop.** Before running any `sensitive` tool, the graph calls `interrupt` with a
   summary of the pending action. The API stores an `approvals` row. Resume uses
   `Command(resume=decision)` only after the approval decision has been authorized and recorded.
   A rejected approval ends the run gracefully and the tool never runs.
5. **What is stored.** Checkpoints hold graph state: the question, the plan, step results and
   messages. They hold no secrets and no tokens. Tool outputs stored in state are the typed output
   models, not raw provider payloads.
6. **Retention.** Checkpoints of finished runs may be deleted after a retention period. The
   `workflow_runs` and `workflow_steps` rows stay as the durable record. The cleanup job belongs
   to Phase 9 operations work.

## Consequences
- Paused runs survive restarts. P4-09 proves it by resuming in a new process.
- Two Postgres drivers now coexist: `asyncpg` for SQLAlchemy and `psycopg` for the checkpointer.
  Both read the same URL.
- Checkpoint tables are not tenant-scoped at the database level. Isolation depends on always going
  through `workflow_runs` first, so tests must cover cross-tenant access to runs and approvals.
  Row-level security remains Phase 5 defense in depth (AMD-025).
