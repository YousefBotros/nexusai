# NexusAI API

A guide to the HTTP API with working examples. The full, generated reference is the OpenAPI
document the API serves at `/openapi.json` (interactive at `/docs`). This page explains the parts
that schema alone does not: who may call what, how identity works, and the flows that span
several calls.

All routes are under `/api/v1`, except the health checks. Examples use `$API`
(`http://localhost:8000` locally).

## Conventions

- **Identity comes from the bearer token only.** No request body accepts `org_id`, `user_id`,
  roles or permissions. Everything you read or change is scoped to your organization.
- **Not yours means 404.** A resource that belongs to another organization, or to another user
  where ownership matters, answers 404, never 403, so its existence is not revealed. A 403 means
  your role lacks the permission for that route.
- **Errors** share one shape, with a request id you can find in the logs:

  ```json
  {"error": {"code": "rate_limited", "message": "Too many requests. Please slow down.", "request_id": "06b3013f…"}}
  ```

  Common codes: `unauthenticated` (401), `forbidden` (403), `not_found` (404), `conflict` (409),
  `payload_too_large` (413), `validation_error` (422), `rate_limited` (429, with `Retry-After`),
  `service_unavailable` (503, a dependency is down).
- **Lists** are paginated with `page` and `size` and return
  `{"items": [...], "total", "page", "size", "pages"}`.
- **Limits:** JSON bodies are capped at 64 KiB. Uploads have their own size limits
  (`MAX_UPLOAD_BYTES`, `MAX_ZIP_*`). Requests are rate limited per user, per organization and per
  address.

## Roles and permissions

Roles map to permissions ([constants.py](../src/nexusai/core/constants.py); migration 0007
seeds the same matrix). Roles are read from Postgres on every request, so a change applies
immediately.

| Permission | employee | manager | dept_admin | org_admin | auditor |
|---|:-:|:-:|:-:|:-:|:-:|
| `documents:read`: answers from documents the access rules allow | ✓ | ✓ | ✓ | ✓ | ✓ |
| `chat:use`: ask questions, keep conversations | ✓ | ✓ | ✓ | ✓ | |
| `workflow:start`: start agent runs | ✓ | ✓ | ✓ | ✓ | |
| `workflow:approve`: decide paused steps | | ✓ | ✓ | ✓ | |
| `documents:write`: upload, list document metadata | | | own dept | ✓ | |
| `documents:classify`: change access level and lifecycle | | | | ✓ | |
| `users:read` | | | | ✓ | ✓ |
| `users:manage`: create users and departments | | | | ✓ | |
| `audit:read`: audit log, security events | | | | ✓ | ✓ |
| `usage:read`: provider cost | | | | ✓ | |
| `tasks:manage`: dead-lettered tasks | | | | ✓ | |
| `eval:run` | | | | ✓ | |

Permissions are about routes. **Document content** is governed separately by the document's
access level and explicit grants ([ADR-0012](adr/0012-fail-closed-document-authorization.md)):
admin roles get no implicit content access.

## Authentication

```bash
# Create an organization and its first org_admin (only while REGISTRATION_ENABLED=true)
curl -s -X POST $API/api/v1/auth/register -H 'content-type: application/json' -d '{
  "organization_name": "AcmeBank", "email": "admin@acmebank.example.com",
  "password": "<strong password>", "full_name": "Olivia Admin"}'

# Sign in: OAuth2 password form; the username is the email
curl -s -X POST $API/api/v1/auth/token \
  -d username=admin@acmebank.example.com --data-urlencode 'password=<strong password>'
# -> {"access_token": "...", "token_type": "bearer", "expires_in": 900,
#     "refresh_token": "...", "refresh_expires_in": ...}

TOKEN=<access_token>
curl -s $API/api/v1/auth/me -H "Authorization: Bearer $TOKEN"
```

| Route | Purpose |
|---|---|
| `POST /auth/register` | Create an organization and its first admin. 403 when registration is turned off. |
| `POST /auth/token` | Sign in. Returns a short-lived access token and a refresh token. |
| `POST /auth/refresh` | Swap a refresh token for a new pair. Refresh tokens rotate; presenting a spent one is treated as theft and revokes the whole family. |
| `POST /auth/logout` | Revoke the current tokens. |
| `GET /auth/me` | Who the token belongs to, with roles and permissions. |

## Organization setup (org_admin)

```bash
H="Authorization: Bearer $TOKEN"
# A department
curl -s -X POST $API/api/v1/departments -H "$H" -H 'content-type: application/json' -d '{"name": "Finance"}'
# A user in it
curl -s -X POST $API/api/v1/users -H "$H" -H 'content-type: application/json' -d '{
  "email": "eli@acmebank.example.com", "password": "<password>", "full_name": "Eli Employee",
  "roles": ["employee"], "department_id": "<finance id>"}'
```

| Route | Permission | Purpose |
|---|---|---|
| `GET /departments` | any member | List departments. |
| `POST /departments` | `users:manage` | Create a department. |
| `GET /users` | `users:read` | List users. |
| `POST /users` | `users:manage` | Create a user with roles and a department. 409 if the email exists. |

## Documents

Uploading is asynchronous: the API stores the file and queues an ingestion job; the worker
parses, chunks, embeds and indexes it. A new document is **not searchable** until an org admin
classifies it, because uploads default to `NEEDS_REVIEW` / `UNDETERMINED`.

```bash
# 1. Upload (multipart)
curl -s -X POST $API/api/v1/documents -H "$H" \
  -F file=@expense_policy.pdf -F department_id=<finance id> \
  -F classification=INTERNAL -F document_type=policy -F 'title=Expense Reimbursement Policy'

# 2. Make it readable by every employee (org_admin; the reason is audited)
curl -s -X POST $API/api/v1/documents/<id>/classification -H "$H" -H 'content-type: application/json' \
  -d '{"access_level": "ALL_EMPLOYEES", "lifecycle_status": "CURRENT", "reason": "Published policy"}'

# 3. Wait for ingestion_status READY
curl -s $API/api/v1/documents/<id>/status -H "$H"
```

| Route | Permission | Purpose |
|---|---|---|
| `POST /documents` | `documents:write` | Upload a new document (PDF, DOCX, TXT, CSV, ZIP). 409 for identical active content. |
| `POST /documents/{id}/versions` | `documents:write` | Add a new version. |
| `GET /documents` | `documents:write` | Metadata list; filter by `department_id`. |
| `GET /documents/{id}` | `documents:write` | Metadata and version history, never file content. |
| `GET /documents/{id}/status` | `documents:write` | Latest ingestion status: `QUEUED`, `PROCESSING`, `READY`, `FAILED` (or `RETIRED` for a replaced version). |
| `POST /documents/{id}/retry` | `documents:write` | Retry a failed ingestion. |
| `POST /documents/{id}/reindex` | `documents:write` | Re-index the latest version. |
| `POST /documents/{id}/classification` | `documents:classify` | Change access level and lifecycle, with a reason. |
| `DELETE /documents/{id}` | `documents:write` | Delete metadata, file and vectors. |

A `dept_admin` sees and manages only their own department's documents.

## Answers

```bash
TOKEN_E=<an employee's token>
curl -s -X POST $API/api/v1/answers -H "Authorization: Bearer $TOKEN_E" \
  -H 'content-type: application/json' \
  -d '{"question": "What is the daily meal limit when travelling?"}'
```

```json
{
  "status": "answered",
  "answer": "The meal limit while travelling is $75 per day.",
  "citations": [{"document_id": "…", "chunk_id": "…", "title": "Expense Reimbursement Policy", "page": null, "rendered": "…"}],
  "conversation_id": "…",
  "rewritten_query": null,
  "...": "…"
}
```

- `status` is `answered` or an abstention. NexusAI abstains when the documents **you** may read
  don't support an answer, rather than guess. It then returns a `message`, and sometimes
  relevant `passages`.
- Send the returned `conversation_id` with the next question to ask a follow-up; it is rewritten
  into a standalone query from the history.
- `POST /answers/stream` returns the same answer as server-sent events: a `stage` event per
  pipeline step (`rewrite`, `retrieve`, `rerank`, `generate`, `verify`), then one `answer` event.
  A failure after the stream opens arrives as an `error` event.

| Route | Permission | Purpose |
|---|---|---|
| `POST /answers` | `chat:use` | Answer a question with citations. |
| `POST /answers/stream` | `chat:use` | The same, streamed (SSE). |
| `GET /conversations` | `chat:use` | Your conversations. |
| `GET /conversations/{id}` | `chat:use` | One of your conversations with its messages. Another user's is 404. |

## Agent runs and approvals

The agent takes a message, decides what it is (a question, a workflow, unclear, small talk, out
of scope) and acts. A workflow with a sensitive step, such as filing an expense, **pauses** until
someone with `workflow:approve` who is not the requester decides.

```bash
# Employee: file an expense in a sentence
curl -s -X POST $API/api/v1/agent/runs -H "Authorization: Bearer $TOKEN_E" \
  -H 'content-type: application/json' \
  -d '{"message": "Taxi from the airport to the client office on 2026-12-22, 19.50 USD."}'
# -> {"id": "<run>", "status": "awaiting_approval", "approvals": [{"id": "<approval>", "status": "pending", ...}], ...}

# Manager in the same department: see and decide
TOKEN_M=<manager token>
curl -s $API/api/v1/approvals -H "Authorization: Bearer $TOKEN_M"
curl -s -X POST $API/api/v1/approvals/<approval>/decision -H "Authorization: Bearer $TOKEN_M" \
  -H 'content-type: application/json' -d '{"decision": "approve", "reason": "Within policy"}'
# -> the run continues: the claim is submitted to the ERP

# Employee: the outcome, with the ERP reference
curl -s $API/api/v1/reimbursements -H "Authorization: Bearer $TOKEN_E"
```

| Route | Permission | Purpose |
|---|---|---|
| `POST /agent/runs` | `workflow:start` | Start a run from a message. |
| `POST /agent/runs/with-receipt` | `workflow:start` | The same, with a receipt file (multipart). |
| `GET /agent/runs/{id}` | `workflow:start` | One of your runs: status, steps, approvals, reply. |
| `GET /agent/runs/{id}/events` | `workflow:start` | Stream a run's steps and final state (SSE). |
| `GET /approvals` | `workflow:approve` | Approvals you may decide: your department's, at a level your role covers; never your own. |
| `POST /approvals/{id}/decision` | `workflow:approve` | `approve` or `reject`, with an optional reason. |
| `GET /reimbursements` | `workflow:start` | Your reimbursement requests. |
| `GET /reimbursements/{id}` | signed in | One of yours; anyone else's is 404. |
| `POST /reimbursements/{id}/resume` | signed in, your own claim | Retry a failed ERP submission with the same idempotency key; it never submits twice. |

Who may approve depends on the amount ([policy data](../src/nexusai/policies/data/acmebank.json)):
a `manager` approves up to the first tier, a `dept_admin` the middle tier, an `org_admin`
anything. Approvals expire if nobody decides.

## Operations (org_admin, auditor)

| Route | Permission | Purpose |
|---|---|---|
| `GET /audit-logs` | `audit:read` | Append-only audit log; filter by `action`, `actor_user_id`, `resource_type`, `resource_id`, `since`, `until`. |
| `GET /security-events` | `audit:read` | Guardrail and authentication events (pattern names and counts, never content). |
| `GET /usage/cost` | `usage:read` | Provider tokens and cost for your organization. |
| `GET /failed-tasks` | `tasks:manage` | Background tasks that used up their retries. |
| `POST /failed-tasks/{id}/replay` | `tasks:manage` | Replay one with a fresh attempt budget. |

## Health

| Route | Purpose |
|---|---|
| `GET /health/live` | The process is up. |
| `GET /health/ready` | Postgres and Qdrant reachable (Redis failing only degrades): `{"status": "ready", "checks": {...}}`. |

`/metrics` (Prometheus) is protected by `METRICS_TOKEN` when one is set.
