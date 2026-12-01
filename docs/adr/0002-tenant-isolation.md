# ADR-0002: Tenant isolation via shared tables + `org_id`, enforced in the repository layer

- **Status:** Accepted
- **Phase:** 1
- **Date:** 2026-12-01

## Context
NexusAI is multi-tenant: one organization must never read or modify another's users,
documents, conversations or runs. Retrofitting isolation later is expensive, so it is
designed in from the first migration. The solution must be simple to operate for a solo
developer, cheap to run, and provable with tests.

## Options considered
1. **Database (or schema) per tenant** — strongest isolation; but per-tenant migrations,
   connection management and cost scale badly, and it is overkill for this project.
2. **Shared tables + `org_id` column, scoping enforced in application code** — one schema,
   trivial migrations; isolation is only as good as the code that adds the filter.
3. **Shared tables + Postgres Row-Level Security** — database-enforced; needs per-request
   session variables and careful connection pooling. Valuable defense in depth.

## Decision
Shared tables with a NOT NULL `org_id` on every tenant-owned table (option 2), with
three layers so a forgotten filter is hard to write:

1. **Repository base class.** `TenantRepository` cannot be constructed without a UUID
   `org_id`, every query it builds is filtered by it, and `add`/`delete` reject entities
   from another org. Application code never receives a raw, unscoped session-query helper
   for tenant tables. The few unavoidable cross-tenant lookups (organizations, global
   roles, login by email) live in one small, clearly named module (`unscoped.py`).
2. **Database constraints.** Related tenant rows reference each other with *composite*
   foreign keys `(org_id, id)`, so the database itself rejects, e.g., a user pointing at
   another org's department.
3. **Guard tests.** A structural test fails if any new table lacks `org_id`; behavior tests
   prove cross-tenant `get`/`list`/`add`/`delete` are impossible and that API users only
   ever see their own org. The `org_id` used for scoping comes from the verified JWT
   (and the user must still exist and be active in that org), never from request input.

Row-Level Security (option 3) is deferred to Phase 5 as Tier 3 defense in depth.

## Consequences
- Simple operations: one schema, one migration path.
- Isolation depends on developers using `TenantRepository`; the guard tests and the
  small `unscoped.py` surface keep that reviewable. Raw SQL/ORM queries outside
  repositories are a review red flag.
- Email is globally unique so login needs no tenant hint; registration therefore reveals
  whether an email exists (acceptable now; revisit with rate limiting in Phase 5).
- Revisit (RLS or per-tenant DBs) if a customer needs contractual hard isolation.
