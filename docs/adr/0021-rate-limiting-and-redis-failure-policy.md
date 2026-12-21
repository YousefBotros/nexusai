# ADR-0021: Rate limiting and what happens when Redis is down

- **Status:** Accepted
- **Phase:** 5
- **Date:** 2026-12-21
- **Plan reference:** P5-03 (#23), P5-04 (#24); decision D9 in `docs/execution-plan.md`; AMD-034
- **Code:** `security/route_policy.py`, `security/rate_limit.py`, `api/rate_limit.py`, `api/deps.py`

## Context
Answers and agent runs call a paid LLM, and uploads cost embedding calls and storage. One user, one
tenant or one script must not be able to use up the shared budget or starve other tenants.
Sign-in needs a limit too, against password guessing.

Two Phase 5 controls depend on Redis: this limiter and the access-token revocation list from P5-03
(logout, refresh-token reuse). The owner chose D9: if Redis is down, read and chat endpoints stay
up (fail open, log a security event) and upload and workflow submission are refused (fail closed).

## Decision
1. **One route classification drives both controls.** Each route is classified from its method
   and route template (never the URL, so changing an id cannot get a fresh window):
   `auth` (register, token, refresh), `read` (GET), `chat` (answers), `agent_run` (POST
   /agent/runs), `upload` (document and version upload), and `write` (every other state change:
   user management, classification, approval decisions, delete, logout).
2. **Sliding-log windows in Redis**, one sorted set per key, checked and updated by a single Lua
   script that uses the Redis server's clock. A request counts against its **user** and its
   **organization**; it is allowed only if every key is under its limit, and a denied request is
   recorded on no key, so retries do not use up the organization's budget. A sliding log is exact,
   unlike a fixed window, which lets a burst of twice the limit through at a window boundary.
   Budgets per minute:

   | Class | Per user | Per organization |
   |---|---|---|
   | auth | 20 per client address | n/a |
   | read | 120 | 1,200 |
   | chat | 20 | 200 |
   | agent_run | 10 | 100 |
   | upload | 10 | 60 |
   | write | 30 | 300 |

3. **Identity for the limiter comes from the token's signature only.** The limiter runs before
   authentication and does not query the database. A request whose token verifies counts against
   the user and organization in it. Any other request counts against the client address,
   including one with a forged token, so a forged token cannot spend another user's budget.
4. **Redis failure policy (D9), the same for both controls.** `read`, `chat` and `auth` fail
   **open** and log it. `upload`, `agent_run` and `write` fail **closed** with 503. D9 did not
   name the other writes. They fail closed because they change state and are rare.
5. Over the limit: **429** with `Retry-After`. Limits are on by default; `RATE_LIMIT_ENABLED=false`
   turns them off (local experiments only). `SECURITY_STATE_BACKEND=memory` gives process-local
   stores for tests and is refused when `APP_ENV=prod`.

## Consequences
- During a Redis outage, a logged-out access token still works on read and chat routes until it
  expires (15 minutes at most). This is the price of D9's availability choice. Refresh-token reuse
  detection is unaffected because it lives in Postgres.
- Logging out, and revoking a family after refresh-token reuse, both need Redis. During an outage
  they return 503. After reuse, the family is already revoked in Postgres when that happens.
- The client address is the socket peer. Behind a reverse proxy every user shares one address for
  `auth` until the proxy's forwarded header is trusted; that is configured with the deployment
  (Phase 10), not here.
- The limiter adds one Redis round trip per request; the revocation check adds another.
- Each fail-open is recorded as a `store_unavailable` security event (P5-06) and logged
  (`rate_limit_skipped`, `revocation_check_skipped`).
