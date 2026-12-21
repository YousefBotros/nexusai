# ADR-0016: Cache keys for query embeddings and retrieval results

- **Status:** Accepted
- **Phase:** 9
- **Date:** 2026-12-21
- **Plan reference:** P9-03 (#54); P9-02 (Redis down → bypass cache); ADR-0012
- **Code:** `cache.py`, `services/answers.py` (`_retrieve`, `build_answer_service`),
  `ingestion/hybrid_index.py` (`on_write`)

## Context
Every question pays for a Jina query embedding, a Qdrant search and a Jina rerank of 30 chunks
before the model is called, and users ask the same questions. Caching them saves latency and the
free-tier tokens the daily caps protect.

A retrieval result is document text. ADR-0012 puts document authorization in Postgres:
retrieval is filtered by the documents the caller may read. A cache must never let a result
computed for one set of permissions be served to another.

## Decision
1. **Two caches, in Redis**, shared by every API process.
   - **Query embedding.** Key: `sha256(model, dimensions, "query", text)`. The vector depends on
     nothing else, so the entry is shared across users and organizations: a hit returns the
     vector of the text the caller sent, which reveals nothing. TTL 7 days
     (`EMBEDDING_CACHE_TTL_SECONDS`).
   - **Retrieval result**, the ranked chunks after rerank. Key:
     `org_id : sha256(index generation, scope hash, query, pipeline)`.
     - The **scope hash** is `sha256(org_id, sorted readable document ids)`, the resolved
       permission scope. The user id is not part of it: colleagues with identical permissions
       share entries, and anyone with a different set of readable documents gets a different key.
       The scope is resolved from Postgres on every request, as before; the cache never decides
       access.
     - The **pipeline** is top_k, candidates, retriever and collection, and reranker model, so a
       configuration change does not reuse old results.
     - A hit is still passed through `enforce_scope`, like a live search.
     - TTL 300 s (`RETRIEVAL_CACHE_TTL_SECONDS`).
2. **Invalidation by generation.** Every write to the serving collection (chunk upsert,
   `is_current` change, document delete) goes through `HybridIndex`, which bumps one global
   counter afterwards, in a `finally`, so a failed or half-done write also invalidates. The
   counter is part of every retrieval key, so old entries are never read again.
   - Global rather than per organization: `set_version_current` does not know the organization,
     and at this scale a write elsewhere costing a few cache misses is cheaper than more plumbing.
   - A new version of a document does not change the readable document ids, which is why the
     scope hash alone is not enough.
3. **What is not cached:** a result ranked without the reranker (the P9-02 fallback), so a
   recovered reranker is used again; any result when the generation cannot be read, since such an
   entry could not be invalidated. Answers are not cached at all: the model call, output screening
   and citation checks run every time.
4. **Redis down → bypass.** Errors become misses and nothing is stored. Each bypass is counted
   (`nexusai_cache_requests_total{result="error"}`, `nexusai_degraded_total{component="cache"}`).
   The Redis calls use 0.5 s timeouts behind a `redis_cache` circuit breaker, so a dead Redis
   costs a short timeout only until the breaker opens.

## Consequences
- A repeated question within five minutes costs no embedding, search or rerank call; within
  seven days, no embedding call.
- Retrieval entries can be stale for at most the TTL if a generation bump fails while Redis is
  otherwise up. That case is logged.
- Hit ratio per cache is on the RAG dashboard. This supersedes AMD-053's "no cache hit ratio"
  (AMD-054).
- `CACHE_ENABLED=false` turns both caches off.
