# ADR-0007: Hybrid retrieval — sparse representation, collection layout, and rank fusion

- **Status:** Accepted (implementation verified on Qdrant 1.12.4; weighted-fusion experiment pending)
- **Phase:** 3
- **Date:** 2026-12-05

## Context

Dense embeddings miss rare, exact terms: identifiers, product names, and unusual vocabulary. The
master plan requires hybrid retrieval (dense + sparse) fused by Reciprocal Rank Fusion, with
weighted fusion available as an experiment. Phase 2 created `nexusai_documents` with a dense vector
and a sparse field that was never populated. Sparse retrieval needs a corpus-level IDF weight, and
the existing sparse configuration has none. Qdrant cannot add an IDF modifier to an existing sparse
field, so the sparse representation requires a new collection. The existing collection must be
preserved until the replacement is validated.

## Options considered

1. **Term frequency only, in the existing collection.** No migration, but without IDF common terms
   dominate scores. Rejected: the owner requires a proper hybrid implementation.
2. **FastEmbed BM25 model.** Adds a dependency, requires model downloads, and adds a second
   tokenizer whose behaviour is harder to pin down. Rejected: a local deterministic tokenizer with
   server-side IDF meets the need without the dependency.
3. **In-process BM25 over candidates.** Scores only the dense candidate pool, so it cannot find
   lexical matches outside that pool. Rejected.
4. **New collection `nexusai_documents_v2` with a sparse field using `Modifier.IDF`.** Server-side
   IDF over the whole collection, one query per path, native RRF. **Chosen.**

Fusion: Qdrant's server-side RRF (`FusionQuery(fusion=RRF)`) against a weighted sum. RRF needs no
score calibration between paths and has no weights to tune. Weighted fusion stays available as a
planned experiment.

## Decision

**Collection `nexusai_documents_v2`:**
- Named dense vector `dense`: cosine, size = `JINA_EMBED_DIMENSIONS` (1024).
- Named sparse vector `sparse`: `Modifier.IDF`, server-computed inverse document frequency.
- Payload indexes: `org_id`, `department_id`, `document_id`, `document_version_id` (keyword) and
  `is_current` (bool), matching the original collection.
- Deterministic point IDs as in Phase 2, so re-running an upsert overwrites instead of duplicating.

**Sparse encoding (`nexusai.rag.sparse`):**
- NFKC normalisation, casefolding, Unicode word tokens, a fixed English stop list (see `STOPWORDS`), and a
  minimum token length of two.
- Token → 32-bit index via BLAKE2b (4-byte digest). Python's `hash()` is never used, because it is
  randomised per process. A test verifies stability across processes.
- Value = term frequency. IDF is applied by the server, so the encoder never needs corpus statistics.
- Expected collisions: by the birthday bound, 10⁵ distinct tokens in a 2³² space give about one
  colliding pair in total (≈1.2). A collision merges two tokens' weights, which slightly reduces
  lexical precision. It cannot affect isolation, because isolation is enforced by filters, not by
  token indices.

**Retrieval (`nexusai.rag.hybrid`):**
- `dense`, `sparse` and `hybrid` modes. Hybrid issues two prefetches (dense and sparse, each with
  candidate limit N) and fuses them with RRF.
- The RetrievalScope filter is applied to the top-level query **and** to each prefetch.
- A stop-word-only query has no lexical signal, so sparse returns nothing and hybrid falls back to
  dense. Empty scopes never query the store.
- Results pass the defence-in-depth check (`enforce_scope`) before being returned.

**Compatibility requirements:**
- Qdrant server 1.12.x is the verified version. Prefetch and fusion are used, and older servers
  are untested.
- `qdrant-client` 1.12.x, pinned to match the server (AMD-019).
- Verified behaviour on 1.12.4: the server applies the top-level `query_filter` during candidate
  generation. Removing the prefetch filters produced the same results in our probe. We keep the
  explicit prefetch filters anyway, so isolation does not depend on that server behaviour.

## Migration and backfill

1. Build `nexusai_documents_v2` alongside the original. The original is not modified or deleted.
2. **Sparse vectors** are derived from the chunk text already stored in the payload, so they need
   no embedding call.
3. **Dense vectors must come from the real Jina embedder.** The current stored vectors came from a
   local stand-in and are not semantic. They must not be copied into v2. Re-embedding the 2,917
   chunks requires a live key.
4. Validate v2 against the original on the golden set. Only the validated result is promoted.
5. Switch the configured collection name. Keep the original for one release, then decommission it
   in a separate change.
6. Chunk boundaries change when the structure-aware chunker becomes the default (see
   `docs/reports/section-metadata-investigation.md`). Stale points for the old chunking must be
   removed in the same operation, so counts match the expected chunk totals.

## Consequences

- Hybrid retrieval depends on a server version and client version that stay aligned. Upgrades must
  be tested against the integration suite.
- Sparse search depends on tokenizer choices. Changing the tokenizer changes sparse vectors, so a
  tokenizer change is a re-index, recorded like a model change.
- The original collection and the v2 collection both hold chunk data until decommissioning. This is
  the cost of a non-destructive migration.
- Evaluation of RRF against weighted fusion is pending and will be reported with measured numbers
  only, after real embeddings exist.
