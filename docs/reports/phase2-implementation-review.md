# Phase 2 implementation review

**Review date:** 2026-12-04  
**Scope:** implementation added after Task 7, based on the repository snapshot `nexusai-after-task7.zip`.

## Implemented in this delivery

- Deterministic metadata enrichment: title, document type, department, declared version, effective date, language hint, and chunk page/section provenance. Business metadata and permissions come from trusted Postgres/manifest fields, not document instructions. Language detection is a conservative Arabic/Latin script heuristic and returns null for short or mixed text.
- Jina embeddings client: pinned `jina-embeddings-v3`, 1024 dimensions, `retrieval.passage`, normalized output, bounded batches, request timeouts, and retry/backoff for network, rate-limit, and server failures. Jina still lists v3 as supported, while newer v5 models are now available; v3 is retained as the repository baseline and must not be silently swapped without re-indexing.
- Qdrant vector store: one collection, named dense cosine vector, reserved sparse vector configuration, payload indexes, deterministic version/chunk point IDs, idempotent upserts, stale-chunk cleanup, and a collection marker that rejects model/dimension mismatches.
- Celery worker: database job leases, per-document tasks, late acknowledgements, retry/backoff, stage updates, periodic recovery dispatch for queued and expired-lease jobs, and deterministic reprocessing.
- Version activation: the new version is indexed before activation; previous current versions are deactivated and retired only after the replacement points exist. Failed indexing restores the previous current-state flags and leaves the previous version available.
- API operations: ingestion status, retry, re-index, and delete endpoints. Delete refuses to race a currently running ingestion job. Re-uploading identical active content to the same document is a no-op; cross-document duplicates in one organization remain conflicts.
- Demo corpus seeding: `scripts/seed_documents.py` and `make seed-docs` load the 100 manifest-backed files into local storage/Postgres and create ingestion jobs. The script is idempotent by manifest document ID and imports the supersession graph (8 mutual/confirmed edges and 1 one-sided/proposed edge).
- Golden evaluation set: `eval/datasets/golden_v0.jsonl` contains 40 examples with document/page/section labels, including version conflicts, unanswerable questions, a restricted-document access case, and an embedded prompt-injection case.
- Security: ACL grants remain authoritative in Postgres per ADR-0012 and are not copied into Qdrant payloads. Restricted audiences are not inferred from free-text access descriptions; ROLE_RESTRICTED and NAMED_RESTRICTED documents remain inaccessible until explicit ACL grants are added.
- Upload metadata fields: optional description, language, declared version, effective date, and expiration date; department and access policy continue to be controlled by the existing authorization/classification services.

## Checks completed in this environment

- Python compile check: `python -m compileall -q src tests scripts` — passed.
- Isolated focused tests (without the repository-wide `tests/conftest.py`): chunking, metadata, and embedding client — **19 passed**.
- Direct metadata and fake-provider smoke checks — passed.
- Corpus parser/cleaner/chunker pass: all **100/100** source files parsed successfully across PDF (29), DOCX (28), CSV (23), and TXT (20), producing **2,917 non-empty chunks** with no processing exceptions.
- Golden dataset structural validation: **40/40** examples have unique IDs, valid manifest document references, and consistent answerable/expected-answer fields.
- Supersession manifest validation: **8 confirmed** mutual edges and **1 proposed** one-sided edge.

## Verification still required

- The full test suite and API/integration tests were not runnable in this environment: required dependencies were missing (`redis`, `aiosqlite`, `qdrant-client`, and `celery`), and package downloads were unavailable. The full-suite attempt stopped at `ModuleNotFoundError: redis`.
- `uv.lock` needs regeneration after adding `celery[redis]`; the lock could not be regenerated offline. Run `uv lock` with network access, then `uv sync`, and commit the resulting lockfile before relying on CI's `uv sync --frozen`.
- The demo seeder has been added but could not be run against Postgres in this environment because the SQLite async driver/Postgres service was unavailable. The 100 documents have been parsed and chunked locally, but have **not** been embedded or indexed into a live Qdrant collection here.
- Live Postgres/Redis/Celery/Qdrant/Jina integration, worker kill/restart recovery, failure injection, and end-to-end version replacement/deletion have not been exercised here.
- Retrieval-metric comparison of recursive versus structure-aware chunking belongs to the Phase 3 baseline experiment and now has the golden set needed to run it.

## Operational start

```bash
uv lock
uv sync
make up
make migrate
make seed
make seed-docs
make run
# In a second terminal
make worker
```

Set `JINA_API_KEY` in the local `.env` before starting ingestion. The `.env` file must never be committed or included in project archives.
