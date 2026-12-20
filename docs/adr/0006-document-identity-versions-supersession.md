# ADR-0006: Document identity, ingestion versions and supersession

- **Status:** Accepted
- **Phase:** 2
- **Date:** 2026-12-03
- **Plan reference:** ADR backlog item #6 (document versioning and re-index strategy)

## Context
The corpus has 100 manifest records. Three different ideas are easy to conflate:

1. **Identity:** the document a manifest record describes (`ACB-HR-001`). It should be stable
   for life, because citations, evaluation labels and access grants refer to it.
2. **Ingestion history:** each time a file is uploaded or updated, it must be indexed and
   possibly replaced. Replacement must never leave a search gap.
3. **Supersession:** a *business* statement that one policy replaces another (for example,
   the 2026 handbook supersedes the 2025 one). This is a relationship between documents.

Treating these as one thing (for example, "version 2 of a document supersedes version 1" or
"the declared version label decides which is newer") loses information and produces wrong
results. The manifest also contains a one-sided declaration (ACB-FIN-013) and two references
to documents that are not in the corpus.

## Options considered
1. **One `version` column on documents.** Simple, but identity, ingestion and lifecycle collapse
   into one field. Re-uploads overwrite history.
2. **Versions as rows, supersession as a column pointing at another version.** Ties business
   relationships to file uploads; a new upload silently breaks the relationship.
3. **Three concepts:** identity table, ingestion-version table, and supersession edges between
   documents (chosen).

## Decision
- `documents`: one row per manifest record. Key: `(org_id, external_id)`. The manifest ID is never renumbered.
  `embedded_document_id` (the ID printed inside the file) is kept as a reference only.
- `document_versions`: one row per ingested file. `version_number` is our sequence. The declared
  label ("2.0", "Final") is stored as `declared_label` and never used for ordering.
  Only one READY version per document is `is_current`.
- **Activation order:** index the new version and verify it; only then, in one transaction,
  retire the previous version and activate the new one. Old rows and original files are kept.
  Old vectors are retained only when historical retrieval needs them, filtered by version.
  Ordinary retrieval never returns inactive versions.
- `document_supersessions`: edges between documents with `relationship_status`
  (PROPOSED or CONFIRMED) and a `basis`. A document has at most one CONFIRMED successor.
  Only the eight mutually declared edges are CONFIRMED. ACB-FIN-013 → ACB-FIN-012 is PROPOSED.
  Dangling references are stored as `unresolved_supersession_refs`, and no edge is created.
- Lifecycle (`lifecycle_status`, from the manifest) and ingestion (`ingestion_status`, per
  version) are separate columns with separate meanings.
- Duplicate content: a SHA-256 match on a current version in the same organization is rejected
  or linked. Unchanged re-uploads are idempotent.

## Consequences
- Re-uploading a changed file never changes what a manifest ID means.
- Supersession can be asserted, reviewed and corrected without touching file history.
- The database enforces most rules (one current version, one confirmed successor, same-org
  references). Lifecycle consistency and cycle prevention are enforced in services and tests.
- Cost: more tables and more joins than a single `version` column. Accepted.
- Revisit if the business needs time-bounded versions (effective periods per version).
