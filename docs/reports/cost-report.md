# Cost report (P11-02)

**Date:** 2026-12-22. **Source:** the `llm_usage` table of the demo stack (production images,
`docker-compose.prod.yml`) after one day of real use: 24 AcmeBank documents ingested, people
asking questions through the web UI, and an expense claim filed, approved and submitted to the
ERP. Every provider call is recorded with its tokens and its cost (P8-02). Nothing here is
simulated.

## Summary

| | Measured |
|---|---|
| Provider calls | 81 (0 without a price) |
| Total provider cost | **$0.0159** |
| Cost of one answered question | **$0.00080** on average, $0.0014 at most |
| Cost of one agent run | **$0.00076** on average ($0.0014 for the expense claim) |
| Cost of ingesting one document | **$0.000035** |
| Actual charge | $0: both providers are on their free tiers |

The prices are the paid-tier rates in price table version `2026-12-21`
(`src/nexusai/observability/prices.py`): Gemini 3.5 Flash Lite at $0.30 per million input tokens
and $2.50 per million output tokens; Jina embeddings and reranker at $0.05 per million tokens.
The table marks those rates as **unverified**: they come from third-party listings, and the
providers' own pages should be checked before quoting a price. The token counts are exact.

## By request type

| Request | Requests | Provider calls | Calls per request | Avg input tokens | Avg output tokens | Avg cost | Max cost | Total |
|---|--:|--:|--:|--:|--:|--:|--:|--:|
| Answer (`/answers`, chat) | 17 | 52 | 3.1 | 2,985 | 137 | $0.000795 | $0.001402 | $0.013515 |
| Agent run | 2 | 4 | 2.0 | 1,041 | 178 | $0.000757 | $0.001388 | $0.001514 |
| Ingestion (one document) | 25 | 25 | 1.0 | 699 | 0 | $0.000035 | $0.000051 | $0.000874 |

An answer is one query embedding, one rerank of 30 candidates, and one or two generation calls
(a follow-up adds a rewrite). The two agent runs differ: the expense claim made three generation
calls in its first request, and the other run made one. Approving a claim and submitting it to
the ERP make no model calls.

## By model

| Provider | Model | Operation | Calls | Input tokens | Output tokens | Cost | Share |
|---|---|---|--:|--:|--:|--:|--:|
| Gemini | gemini-3.5-flash-lite | generate | 28 | 22,712 | 2,684 | $0.013524 | 85% |
| Jina | jina-reranker-v2-base-multilingual | rerank | 14 | 29,789 | 0 | $0.001489 | 9% |
| Jina | jina-embeddings-v3 | embed | 39 | 17,805 | 0 | $0.000890 | 6% |

Generation is 85% of the cost even though the reranker reads more tokens, because output tokens
cost about eight times as much as input tokens, and output includes the model's thinking tokens.

## What it would cost at scale

Arithmetic on the measured averages, at the same unverified paid rates. These are projections,
not measurements.

| Scenario | Monthly volume | Provider cost per month |
|---|---|--:|
| A 200-person organization, 5 questions per person per working day | 22,000 answers | about $17.50 |
| The same organization, 1 expense claim per person per month | 200 agent runs | about $0.30 (at the claim's $0.0014) |
| A 1,000-document library, re-indexed in full once | 1,000 ingestions | about $0.04 (once) |

The provider cost is small next to hosting. The prepared cloud deployment
([ADR-0018](../adr/0018-hosting-and-cost.md)) estimates about $65 a month for production alone,
about $115 with staging running too, or about $5 a month plus about $2 per demo day when parked.
None of that is spent today: the live cloud rollout (P10-06) is on hold, and the demo runs on one
machine.

## Controls

- **Daily token caps** per provider (`GEMINI_DAILY_TOKEN_CAP`, `JINA_DAILY_TOKEN_CAP`), counted
  per UTC day in Redis across the API and workers. Past a cap, answers report "temporarily
  unavailable" and the reranker falls back to hybrid order. The demo runs with 500,000 and
  2,000,000.
- **Cost per organization** is served at `GET /api/v1/usage/cost` (org_admin), by model and by
  day, and exported to Prometheus as `nexusai_provider_cost_usd_total` and `nexusai_provider_tokens_total` (Phase 8).
- **Unknown is not free:** a call whose provider reports no token counts, or whose model has no
  price, is counted as unpriced and reported, not recorded as $0.
- **Choices that keep it low**, from the measurements in [ADR-0020](../adr/0020-default-rag-pipeline-and-streaming.md):
  multi-query and context compression stay off because they cost extra calls for no measured
  gain; only the top 8 of 30 candidates reach the prompt.

## Limits of this report

- One day and a small volume: 17 answers and 2 agent runs. The averages will move with
  question length and conversation history. The evaluation runs (about 400 Gemini requests,
  [evaluation report](evaluation-report.md)) used the same model and pipeline, but their costs
  were not recorded per request, so they are not included here.
- The prices are unverified, as noted above.
- Hosting costs are ADR-0018's estimates, not bills.

## How to reproduce

```sql
-- in the stack's Postgres
with r as (
  select coalesce(request_id, id::text) rid,
         case when run_id is not null then 'agent run'
              when conversation_id is not null then 'answer'
              when user_id is null then 'ingestion' else 'other' end kind,
         count(*) calls, sum(coalesce(input_tokens,0)) tin,
         sum(coalesce(output_tokens,0)) tout, sum(cost_usd) cost
  from llm_usage group by 1, 2)
select kind, count(*) requests, sum(calls) calls, avg(tin), avg(tout), avg(cost), max(cost), sum(cost)
from r group by kind;
```

Or, as an org admin: `GET /api/v1/usage/cost`.
