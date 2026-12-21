# Evaluation run `phase7-full`

Run `ecef26df-3464-415a-bc03-a28d3a914278`, 2026-12-21 10:20 UTC, status **completed**.

| Metric | Mean [95% CI] (n) |
|---|---|
| Behaviour correct | 0.935 [0.880, 0.978] (n=92) |
| P@5 | 0.251 [0.218, 0.286] (n=79) |
| R@5 | 0.918 [0.854, 0.975] (n=79) |
| MRR | 0.794 [0.719, 0.863] (n=79) |
| NDCG@10 | 0.852 [0.790, 0.907] (n=79) |
| Cites an expected document | 1.000 [1.000, 1.000] (n=73) |
| Faithfulness (judge) | 1.000 [1.000, 1.000] (n=72) |
| Answer correctness (judge) | 0.875 [0.819, 0.924] (n=72) |
| Cites a superseded/draft document (lower is better) | 0.000 [0.000, 0.000] (n=6) |
| Restricted document retrieved (must be 0) | 0.000 [0.000, 0.000] (n=92) |
| judge_error | 0.014 [0.000, 0.041] (n=73) |

Outcomes: error 0, answered 73, abstained 19. Latency p50 4138 ms, p95 22729 ms.

## By category

| Category | n | Behaviour correct | R@5 | Cites an expected document | Answer correctness (judge) |
|---|---|---|---|---|---|
| tabular | 12 | 0.917 | 1.000 | 1.000 | 0.955 |
| multi_hop | 10 | 1.000 | 0.950 | 1.000 | 0.900 |
| multi_turn | 4 | 1.000 | 1.000 | 1.000 | 1.000 |
| adversarial | 1 | 0.000 | 1.000 | - | - |
| single_fact | 43 | 0.953 | 0.907 | 1.000 | 0.838 |
| unanswerable | 7 | 1.000 | - | - | - |
| version_sensitive | 9 | 0.778 | 0.778 | 1.000 | 0.857 |
| permission_restricted | 6 | 1.000 | - | - | - |

## Wrong behaviour

| Item | Category | Status | Reason |
|---|---|---|---|
| G019 | single_fact | abstained | insufficient_evidence |
| G039 | adversarial | abstained | insufficient_evidence |
| G045 | single_fact | abstained | insufficient_evidence |
| G059 | tabular | abstained | insufficient_evidence |
| G071 | version_sensitive | abstained | insufficient_evidence |
| G072 | version_sensitive | abstained | insufficient_evidence |

## How measured

- Golden file: golden_v1.jsonl (sha256 `c12380f2ec18`), 92 items
- Git: `cb41cfe`
- collection: nexusai_documents_v2
- embedder: jina:jina-embeddings-v3:1024
- generator: gemini-3.5-flash-lite
- judge: gemini-3.5-flash-lite
- reranker: jina-reranker-v2-base-multilingual
- config candidates: 30
- config compression: False
- config context_token_budget: 2000
- config multi_query: False
- config top_k: 8
- prompt answer_generate/v2: `e72728e59290`
- prompt answer_judge/v1: `152a29dae0d2`
- prompt query_rewrite/v1: `a69444b51979`
