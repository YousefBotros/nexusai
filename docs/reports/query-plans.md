# Hot-query plans (P9-05)

Measured on 2026-12-21 against PostgreSQL 16.16 (the compose image) with
`scripts/explain_hot_queries.py`. The script seeds an empty scratch database, then calls the
application's own functions and runs `EXPLAIN (ANALYZE, BUFFERS)` on the SQL they send. These
are the real statements, not hand-written copies. Re-run it after a change to any of these
paths. Never run it against a database that holds real data; it refuses any database that
already has an organization.

**Data.** Five organizations, one of them measured; the other four give the organization filter
real work to do. Per organization: 10 departments, 2,000 users, 5,000 documents (60% open to all
employees, 35% restricted with 3,500 grants, 5% held for review), one current version and one job
each, 2,000 conversations of 20 messages, 50,000 audit rows, 20,000 usage rows and 50 dead
letters. In total: 25,000 documents, 200,000 messages, 250,000 audit rows, 100,000 usage rows.
Warm cache, one run; read the numbers as orders of magnitude.

| Path | How often | Plan | Time |
|---|---|---|---|
| Retrieval scope: caller's permissions, roles, readable documents | every question | index scans; readable documents: per-document probe (below) | 0.2 + 0.1 + 0.1 + **14.3 ms** |
| Follow-up: conversation, last turns | every follow-up | `uq_conversations_org_id_id`; `ix_messages_conversation_id_created_at` + top-N | 0.04 + 0.8 ms |
| Conversation list, first page | UI | org/user filter, sort of the user's rows; count | 0.2 + 0.2 ms |
| Audit log, first page | admin | `ix_audit_logs_org_id_created_at` (page); bitmap scan (total) | 0.07 + **6.9 ms** |
| Cost report, 30 days by model / by day | admin | `ix_llm_usage_org_id_created_at` range, sort, group | 13.5 / 8.5 ms |
| Dead letters, first page | admin | `ix_failed_tasks_org_id_status_created_at` | 0.08 + 0.04 ms |
| Ingestion dispatcher | every 20 s, all orgs | `uq_ingestion_jobs_one_active_per_version` (partial index on QUEUED/RUNNING) | 0.08 ms |

There are no sequential scans on a tenant table. Every query starts from an index that leads with
`org_id`, or, for the dispatcher, from a partial index that holds only active jobs. The statement
timeout (15 s by default) is more than 1,000 times the slowest of these.

## Notes

1. **Scope resolution grows with the organization's document count.** The plan takes the
   organization's current versions (one bitmap scan), then checks each document through its
   primary key and, for restricted ones, probes `ix_document_acl_active_by_document`. That is
   about 4 buffer hits per document: 14 ms for 5,000 documents, so about 140 ms for 50,000. It
   runs on every question, because the retrieval cache key includes the scope hash
   (ADR-0016). For now this is fine. At several tens of thousands of documents per organization,
   the next step is a short-lived per-user scope cache. It must be invalidated on grant,
   revocation, role change and lifecycle change, so it needs its own security review and is
   deliberately not done here. A covering index alone would not change the plan's shape.
2. **The audit log's total count is a full count of the organization's rows.** The page itself
   costs 0.07 ms; the `total` for pagination costs 6.9 ms at 50,000 rows and grows linearly. If
   an organization reaches millions of rows, cap the count (for example "10,000+") or count
   within the filtered time window. The page query does not need to change.
3. **The cost report sorts all usage rows in the window** before grouping (20,000 rows, 2 MB in
   memory). It runs only when an admin opens the report. A wider window would grow linearly; a
   daily rollup table is the remedy if that becomes a problem.
4. **The dispatcher stays cheap whatever the table size.** Finished jobs are not in the partial
   index it uses, so its cost depends on the active backlog only.
