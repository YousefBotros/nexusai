# Plan amendments

`NexusAI_Project_Plan.md` remains the source of truth and is **not modified**. This file records
every deliberate deviation or clarification, with the owner's approval, so the plan and the
implementation can be reconciled later.

| ID | Area | Master plan says | Implementation does | Status | Reference |
|----|------|------------------|---------------------|--------|-----------|
| AMD-001 | Versioning | "uploading a changed file creates a new version" (Phase 2) | Three separate concepts: stable document identity (`documents`), ingestion history (`document_versions`), and supersession between documents (`document_supersessions`). Ingestion versions are never used for lifecycle. | Accepted | ADR-0006 |
| AMD-002 | Authorization source | "ACL fields in Postgres *and* in Qdrant payloads" (Phase 5) | Postgres is the only permission source. Qdrant payloads carry identifiers and flags for filtering, never permissions. Retrieval resolves readable document IDs in Postgres first. | Accepted | ADR-0012 |
| AMD-003 | Interim read rules | Starter matrix: `documents:read` for "own dept" | `ALL_EMPLOYEES` and `PUBLIC` are readable by any active member of the same organization, across departments. Other access levels need explicit grants. Department boundaries apply to role and department grants. Revisit in Phase 5. | Accepted (owner ruling) | ADR-0012 |
| AMD-004 | Metadata vs content | Not specified | Admin roles grant no content access. Metadata and ingestion status visibility is scoped (`org_admin` org-wide, `dept_admin` department) and never implies content access. The metadata query ships in Task 3. | Accepted | ADR-0012 |
| AMD-005 | Unresolved access | Not specified | `NEEDS_REVIEW` documents are ingested and indexed but never readable. No grant overrides this. Grant creation refuses them. | Accepted | ADR-0012 |
| AMD-006 | Injection documents | Injection handling mainly Phase 5 | The 7 flagged documents are ingested unchanged. Flags are carried to version and chunk level in Phase 2. Phase 3 treats retrieved text as untrusted data and includes injection cases in evaluation. Phase 5 still owns the deterministic action boundary. | Accepted | Phase 2 decision 5 |
| AMD-007 | Lifecycle vs ingestion | Not specified | `lifecycle_status` (from the manifest) and `ingestion_status` (per version) are separate columns with separate meanings. | Accepted | ADR-0006 |
| AMD-008 | Supersession evidence | Not specified | Mutually declared supersessions are CONFIRMED. A one-sided declaration (ACB-FIN-013 → ACB-FIN-012, found only in a draft's status line) is PROPOSED. Dangling references are stored as unresolved text and create no edge. | Accepted | ADR-0006 |
| AMD-009 | Foreign-key delete behavior | Not specified | Tenant-table composite foreign keys use the default `NO ACTION`, as Phase 1 does. The migration adds no cascading drops. The organization foreign key keeps the existing Phase 1 `ON DELETE CASCADE` pattern for every tenant table; review before production. | Accepted, review pending | ADR-0006 |
| AMD-010 | ADR numbering | ADR backlog: #6 versioning, #12 authorization | Those numbers are used (`ADR-0006`, `ADR-0012`). An earlier proposal named the authorization ADR `ADR-0019`; that number is retired. | Accepted | docs/adr/ |
| AMD-011 | Storage of hashes | Phase 2: "SHA-256 content hash per org" | SHA-256 is computed during ingestion and stored on the version. No hash is written into the manifests. | Accepted | Phase 2 decision 7 |
