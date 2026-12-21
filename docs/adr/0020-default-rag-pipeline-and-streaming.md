# ADR-0020: Default RAG pipeline and answer streaming

- **Status:** Accepted
- **Phase:** 3
- **Date:** 2026-12-21
- **Plan reference:** P3-08 (#11); decisions D3, D4 and D8 in `docs/execution-plan.md`; AMD-026, AMD-027
- **Evidence:** `eval/reports/ablation-2026-12-21.md`, `docs/experiments.md`

## Context
Phase 3 added several optional retrieval steps: hybrid dense + sparse search with RRF, a
cross-encoder reranker, multi-query expansion, follow-up rewriting and context compression. Each
one adds latency, provider calls or both. The default pipeline should include only the steps that
measurably help.

The answer endpoint also needs to show progress, because a full answer takes several seconds.
Answers are checked after generation (citations are verified and the system may abstain), so the
raw model output cannot be shown while it is being generated.

## Measurement
The ablation runs over 38 scored questions from golden v0, with the same collection
(`nexusai_documents_v2`, structure-aware chunks, 2,983 chunks) for every configuration. Values are
means, with 95% bootstrap confidence intervals in the report.

| Config | R@5 | MRR | NDCG@10 | p95 latency |
|---|---|---|---|---|
| dense | 0.750 | 0.449 | 0.550 | 0.6 s |
| hybrid | 0.750 | 0.590 | 0.662 | 0.5 s |
| hybrid + multi-query | 0.697 | 0.526 | 0.610 | 5.4 s* |
| hybrid + rerank | 0.868 | 0.678 | 0.756 | 1.1 s |
| hybrid + multi-query + rerank | 0.895 | 0.682 | 0.766 | 24.9 s* |

\* Includes a deliberate pause between model calls to stay within free-tier quotas, so these
latencies overstate production latency. Multi-query still costs one extra model call and four
searches per question.

Compression on the hybrid top 8 cut the estimated prompt from 635 to 481 tokens (−24%). The
expected evidence kept a query term in 33 of 33 questions.

## Decision
1. **Default retrieval is hybrid (RRF) + rerank.** It fetches 30 candidates, the reranker is
   `jina-reranker-v2-base-multilingual`, and the top 8 go to the prompt. This is the largest gain
   measured: NDCG@10 rose from 0.550 (dense) to 0.756, and Recall@5 from 0.750 to 0.868. It costs
   about 0.6 s of p95 latency. If the reranker fails, the answer uses the hybrid order and a
   warning is logged (ADR-0008). The ablation runner fails instead, so a measurement never hides
   a fallback.
2. **Multi-query stays off** (`MULTI_QUERY_ENABLED=false`). On its own it lowered every metric.
   With rerank it adds +0.010 NDCG@10, well inside the confidence interval, for an extra model
   call. It stays available behind the flag.
3. **Follow-up rewriting is on** whenever a conversation has history. It cannot be measured on
   golden v0, which has no multi-turn items, so it is measured in Phase 7.
4. **Compression stays off** (`CONTEXT_COMPRESSION_ENABLED=false`) until Phase 7 measures answer
   quality. Retrieval metrics cannot show whether a shorter context changes answers.
5. **Structure-aware chunking is the default** (`CHUNKING_STRATEGY=structure`). All 100 documents
   were re-indexed through the normal ingestion path (AMD-026).
6. **Streaming (D8).** `POST /api/v1/answers/stream` sends server-sent events: one `stage` event
   per pipeline step that actually runs (`rewrite`, `retrieve`, `rerank`, `generate`, `verify`),
   then exactly one `answer` event with the verified answer, identical to the `/answers` body.
   Raw model tokens are never streamed. Authentication, validation, configuration and
   conversation ownership fail with normal HTTP status codes before the stream opens. Failures
   after that end the stream with an `error` event (503 or 500) and store nothing.

## Consequences
- Every answer makes one rerank call. A reranker outage degrades ranking quality but does not
  fail the answer.
- Generation uses `gemini-3.5-flash-lite` (AMD-027), because Google retired `gemini-2.5-flash`
  for this key and the free quota of `gemini-3.5-flash` is 20 requests per day.
- **Known limit:** provider clients are synchronous and run on the event loop, so stage events
  can arrive in bursts instead of in real time. Moving those calls to worker threads is Phase 9
  work.
- Golden v0 has 38 scored questions, so the confidence intervals are wide. The dense versus
  hybrid + rerank gap on NDCG@10 is clear. Smaller differences are not. Golden v1 (D7, about 90
  items) narrows them in Phase 7.
