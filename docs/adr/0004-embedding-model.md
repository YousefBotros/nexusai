# ADR-0004: Pin Jina Embeddings v3 at 1024 dimensions

- **Status:** Accepted
- **Phase:** 2
- **Date:** 2026-12-04

## Context
NexusAI needs a multilingual dense embedding model for the initial retrieval pipeline. The
model name and vector dimension must remain stable for every point in one Qdrant collection;
changing either requires a new collection and re-index.

## Decision
Use `jina-embeddings-v3` with the `retrieval.passage` task, normalized vectors, and 1024 dimensions.
The model name and dimension are configurable but pinned by `.env.example` defaults. The Jina
client sends bounded batches and retries rate-limit and server errors with exponential backoff.
The Qdrant collection stores the model name/dimension in application configuration; changing
these settings requires re-indexing into a compatible collection before switching traffic.

## Consequences
The initial collection uses 1024-dimensional cosine vectors. A smaller Matryoshka dimension or a
newer Jina model is a deliberate migration, not a silent configuration change.
