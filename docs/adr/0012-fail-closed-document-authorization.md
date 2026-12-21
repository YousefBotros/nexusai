# ADR-0012: Fail-closed document authorization, resolved in Postgres

- **Status:** Accepted
- **Phase:** 2; updated in Phase 5 (P5-10)
- **Date:** 2026-12-03
- **Plan reference:** ADR backlog item #12 (authorization model: RBAC + document ACL, and where enforced)

## Context
Retrieval must never return content a user may not read. The plan places document ACLs in
Postgres and in Qdrant payloads. Copying permissions into Qdrant creates a second source of
truth: revocations can be missed, and a stale payload can fail open. The corpus also carries
access levels the starter role matrix cannot express ("Audit Committee, CEO, CFO" or "CISO and
named recipients").

## Options considered
1. **Permissions in Qdrant payloads, filtered at search time.** Fast, but revocation depends on
   re-indexing; stale data can fail open.
2. **Postgres grants, resolved per request before retrieval (chosen).** Authoritative and
   immediately consistent. Costs one query per request and a larger filter list.
3. **Postgres row-level security as the only control.** Strong, but harder to combine with
   vector search and not yet needed. Deferred to Phase 5 as defense in depth.

## Decision
1. **Authority.** Postgres decides. Qdrant payloads hold `org_id`, `document_version_id` and
   `is_current` for filtering only. Retrieval resolves the readable document IDs in Postgres,
   then filters Qdrant by those IDs.
2. **Tenant gate.** The user must be an active member of the document's organization. A missing
   or inactive user yields an empty set.
3. **Hard gates, checked before any grant.** `NEEDS_REVIEW` documents are never readable.
   Retrieval uses only `CURRENT` documents unless a historical mode is explicitly requested.
   `UNDETERMINED` documents are excluded by default. No grant overrides these gates.
4. **Access levels.**
   - `ALL_EMPLOYEES` and `PUBLIC`: any active member of the same organization, across departments.
     `PUBLIC` is organization-scoped, never global.
   - `ROLE_RESTRICTED` and `NAMED_RESTRICTED`: only explicit, active grants.
5. **Grants** are additive. There are no deny rules. Each grant names exactly one principal:
   - **Role, DEPARTMENT scope (default):** the user has the role and belongs to the document's department.
   - **Role, ORGANIZATION scope (explicit only):** the user has the role in any department of the organization.
   - **Department:** the user belongs to the named department.
   - **User:** the grant names this user.
   A user can read a document when any matching grant is active. Revoking one grant removes only
   its access. Revocation takes effect at the next resolution, with no re-login.
6. **No implicit administrator access.** Admin roles grant no content access. An `org_admin`
   with no department cannot match a department-scoped role grant, which fails closed.
7. **Metadata is separate.** Metadata and ingestion-status views are scoped by role and
   department (`org_admin` org-wide, `dept_admin` department, others none) and never imply content access.
8. **Roles come from the database at resolution time**, not from the token, so a role change
   applies immediately.

## Consequences
- A missed grant denies access. A missed revocation cannot leak content, because permissions are
  never copied.
- The interim `ALL_EMPLOYEES` rule lets employees read open documents across departments. That is
  a deliberate deviation from the starter matrix (AMD-003), to be revisited in Phase 5.
- Each request performs a Postgres resolution before retrieval. With 100 documents this is trivial;
  for larger corpora, the approach needs a cached, invalidated visibility set. Noted for Phase 9.
- Grants do not yet record a time window (for example, a temporary grant expires). Possible Phase 5 work.
- Rules are implemented in `nexusai.services.access` and covered by tests on the real manifest and
  on synthetic tenants.

## Phase 5 update (2026-12-21)
What Phase 5 changed in this model, and what it decided not to change:

1. **A permission gate before the document rules.** Roles now carry permissions (P5-02, AMD-033).
   `resolve_scope` returns an empty scope when the user's roles lack `documents:read`, before any
   access level or grant is checked. All five roles hold it today. The gate exists so a future
   role without it (for example a service account) fails closed instead of inheriting the
   access-level rules.
2. **Roles and permissions are read from Postgres on every request** (P5-01), not only during
   resolution. The token carries identity only, so removing a role takes effect on the next
   request.
3. **Model output cannot widen the scope.** The scope is resolved before retrieval and passed to
   the store as a filter. Citations are kept only when their chunk id was in the retrieved set.
   The P5-09 suite (`docs/reports/security-report.md`) runs a model that forges citations to
   restricted and cross-tenant chunks; none of their text reached a prompt or a response, and
   widening the scope in a deliberately broken build made the suite fail.
4. **`ALL_EMPLOYEES` across departments (AMD-003): kept.** Phase 5 revisited it, as planned. The
   access level is the document's own label, and in the corpus it means every employee.
   Department-limited documents use `ROLE_RESTRICTED` or `NAMED_RESTRICTED` with department or
   role grants. Narrowing `ALL_EMPLOYEES` to the owning department would hide company-wide
   policies, such as travel and expenses, from most of the people they apply to. The owner can
   still reverse this; it would be a one-line change in `nexusai.services.access`, plus its tests.
5. **Still deferred.**
   - Postgres row-level security as a second line of defence is a Tier 3 deferral (AMD-025).
     Tenant isolation rests on `TenantRepository` and the cross-tenant suite in
     `tests/security/`.
   - Time-limited grants were not built.
   - Caching the visibility set remains Phase 9 work.
