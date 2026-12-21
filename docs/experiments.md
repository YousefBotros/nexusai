# Experiments

Dated measurement results, newest last.

## Ablation 2026-12-21

| Config | P@5 | R@5 | MRR | NDCG@10 | Latency p95 (ms) |
|---|---|---|---|---|---|
| dense | 0.153 [0.126, 0.179] | 0.750 [0.605, 0.882] | 0.449 [0.338, 0.564] | 0.550 [0.449, 0.647] | 572 |
| hybrid | 0.158 [0.126, 0.184] | 0.750 [0.605, 0.868] | 0.590 [0.459, 0.711] | 0.662 [0.541, 0.768] | 516 |
| hybrid+multiquery | 0.147 [0.116, 0.179] | 0.697 [0.553, 0.842] | 0.526 [0.398, 0.656] | 0.610 [0.491, 0.725] | 5350 |
| hybrid+rerank | 0.200 [0.163, 0.237] | 0.868 [0.763, 0.974] | 0.678 [0.551, 0.796] | 0.756 [0.643, 0.854] | 1133 |
| hybrid+multiquery+rerank | 0.200 [0.168, 0.232] | 0.895 [0.789, 0.974] | 0.682 [0.559, 0.799] | 0.766 [0.656, 0.858] | 24864 |

Means with the 95% bootstrap confidence interval in brackets. Latency is the whole search step for one question, including embedding, model and rerank calls.

| Compression (hybrid results) | Without | With |
|---|---|---|
| Mean estimated prompt tokens, top 8 chunks | 635.4 | 481.1 |
| Questions whose expected chunk keeps a query term | - | 1.000 (33/33) |

Compression is not a ranking change, so it is measured on the hybrid results (top 8 chunks, token budget 2000). Tokens are estimated as characters / 4 over chunk text.

Query rewriting is not in this table: golden v0 has no multi-turn items (measured in Phase 7 with multi-turn items).

### How measured

- Golden file: golden_v0.jsonl, 38 scored questions
- Pool: top 10 chunks per question; rerank candidates: 30
- Collection (all configs): nexusai_documents_v2
- Embedder: jina:jina-embeddings-v3:1024
- Rerank model: jina-reranker-v2-base-multilingual
- LLM (multiquery): gemini-3.5-flash-lite
- Git SHA: ea09533
