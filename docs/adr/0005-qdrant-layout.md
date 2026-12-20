# ADR-0005: One Qdrant collection with tenant and document identity filters

- **Status:** Accepted
- **Phase:** 2
- **Date:** 2026-12-04

## Context
The demo has two organizations and a small corpus. A collection per tenant would add operational
and migration overhead without improving the application-level authorization boundary.

## Decision
Use one `nexusai_documents` collection with a named `dense` cosine vector and a reserved `sparse`
vector for Phase 3. Create payload indexes for `org_id`, `document_id`, `document_version_id`, and
`is_current`. Point IDs are deterministic for a document version and chunk index, so reprocessing
upserts the same points. A reserved configuration marker stores the embedding model name and
dimension; an existing collection with a missing/mismatched marker or vector dimension is rejected
instead of silently mixing incompatible embeddings.

Postgres remains the authorization source of truth (ADR-0012). Qdrant payloads do not contain
ACL grants or role lists. Retrieval must first resolve the caller's readable document IDs in
Postgres, then filter Qdrant by tenant, document identity, and current version.

## Consequences
The collection is easy to operate and tenant-aware. Authorization changes do not require vector
re-indexing. Sparse configuration exists now, but sparse values and hybrid queries are Phase 3 work.
Changing embedding dimensions requires a compatible collection migration and re-index.
