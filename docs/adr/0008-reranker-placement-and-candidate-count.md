# ADR-0008: Reranker placement and candidate count

- **Status:** Accepted for implementation. Candidate count and top-k are defaults, not measured optima.
- **Phase:** 3
- **Date:** 2026-12-05

## Context

Hybrid retrieval returns fused candidates that are ranked by rank-based RRF scores. A cross-encoder
reranker reads query and passage together and usually orders them better, at the cost of latency and
a provider call. The master plan asks for reranking over 20–50 candidates, keeping 5–8.

## Options considered

1. **No reranker.** Lowest latency and cost. Relies entirely on RRF ordering.
2. **Rerank the full hybrid candidate pool before tenant filtering.** Rejected: would send
   unauthorized passages to an external provider.
3. **Rerank after authorization and filtering, over the top N fused candidates.** Chosen. Only
   chunks the user may read ever leave the system.
4. **Local cross-encoder.** Avoids a provider call but adds a model dependency and hosting cost.
   Deferred; the provider interface allows it later.

## Decision

- Reranking runs **after** RetrievalScope filtering and RRF fusion, over at most
  `RERANK_CANDIDATES` chunks (default 30).
- The reranker returns at most `RERANK_TOP_K` chunks (default 8).
- Provider: Jina rerank endpoint `POST https://api.jina.ai/v1/rerank`, behind `JinaReranker`.
  Only the passage text, the query, and the model name are sent. No identifiers, grants, or
  organization metadata leave the system.
- The model name is **required configuration** (`JINA_RERANK_MODEL`). It was not confirmed from the
  public documentation, so it has no default. Until it is set, reranking is disabled and the
  pipeline returns fused results.
- Failures are classified. A rate limit or timeout falls back to fused order and records the reason.
  A malformed response is treated as a failure, never as a ranking.

## Consequences

- Latency adds one provider round trip per query. The Phase 3 latency table must report it
  separately from retrieval latency.
- Quality gain is **unmeasured**. It must be measured on the golden set with live credentials before
  the default is kept. If it does not improve on the metrics, the stage stays disabled.
- Changing the candidate count changes cost and latency, not authorization.
