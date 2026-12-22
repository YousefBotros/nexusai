# Runbook

How to operate NexusAI: start and stop it, release, roll back, restore, rotate secrets, replay
failed work, and what to do when an alert fires. The commands are for the production Compose
stack (`docker-compose.prod.yml`), the deployment in use today. The cloud equivalents live in
[deployment.md](deployment.md).

All commands run in the repository root. Shorthand used below:

```
alias prod='docker compose -f docker-compose.prod.yml --env-file .env.prod --profile demo'
```

## Start, stop, status

```
prod up -d --build          # build the images and start everything; migrations run first
prod ps                     # every service should be "healthy"
curl -s localhost:8000/health/ready   # {"status":"ready","checks":{"postgres":"ok","redis":"ok","qdrant":"ok"}}
prod logs -f api worker     # JSON logs; filter by request_id
prod down                   # stop; data stays in the named volumes
prod down -v                # stop AND delete all data (asks nothing: be sure)
```

The UI is on `127.0.0.1:8200` and the API on `127.0.0.1:8000`; the stores are on an internal
network with no published ports.

**Sharing a demo.** A Cloudflare quick tunnel gives a temporary HTTPS address without an
account. Run it as a container on the stack's network:

```
docker run -d --name nexusai-tunnel --restart unless-stopped --network nexusai-prod_edge \
  --dns 1.1.1.1 cloudflare/cloudflared:latest tunnel --no-autoupdate --url http://ui:8200
docker logs nexusai-tunnel 2>&1 | grep trycloudflare      # the address; it changes on restart
docker rm -f nexusai-tunnel                                # stop sharing
```

`--dns 1.1.1.1` matters on WSL, whose resolver cannot answer the SRV lookups cloudflared needs.
Keep `REGISTRATION_ENABLED=false` while the address is public.

## Release

```
git pull
prod up -d --build          # rebuilds changed images; the migrate job runs before the API starts
prod ps && curl -s localhost:8000/health/ready
```

A failed migration keeps the API down (it depends on `migrate` completing), so a bad schema
change never serves traffic. Read `prod logs migrate`.

For a scripted end-to-end check (sign in, upload, cited answer, claim, approval, ERP), see
`scripts/smoke_cloud.sh`; it works against any API address.

## Roll back

```
git checkout <previous good commit>
prod up -d --build
```

Images are tagged `local` by default; set `IMAGE_TAG` in `.env.prod` to keep several versions
side by side and switch with `IMAGE_TAG=<tag> prod up -d`.

Migrations are not rolled back automatically. If the release added a migration, decide first
whether the old code can run on the new schema. If it cannot, run `alembic downgrade` to the
previous revision inside the API image, or restore the backup taken before the release.

## Back up and restore

The full procedure, including the restore drill that proves a backup works, is in
[runbooks/backup-restore.md](runbooks/backup-restore.md). In short: `make backup` writes a
Postgres dump, Qdrant snapshots and a manifest with row and point counts; the restore checks the
counts and checksums before it reports success. Redis is not backed up: it holds only
rebuildable state.

Take a backup before every release that includes a migration. Stop the worker first
(`prod stop worker`) so no ingestion writes during the dump.

## Rotate a secret

Generate each new value with `python -c "import secrets; print(secrets.token_hex(32))"`, put it
in `.env.prod`, then:

| Secret | Steps | Effect |
|---|---|---|
| `GEMINI_API_KEY`, `JINA_API_KEY` | edit, `prod up -d` | none; new calls use the new key. Revoke the old key at the provider. |
| `JWT_SECRET_KEY` | edit, `prod up -d` | every access and refresh token becomes invalid: everyone signs in again. Do it after a suspected leak. |
| `METRICS_TOKEN` | edit, `prod up -d`, update the Prometheus scrape config | none |
| `ERP_API_KEY` | edit, `prod up -d` (API and mock ERP read it together) | none |
| `REDIS_PASSWORD`, `QDRANT_API_KEY` | edit, `prod up -d` (the stores read it at start) | a few seconds of degraded service while containers restart |
| `POSTGRES_PASSWORD` | the image sets it only when the volume is first created, so change it in the database first: `prod exec postgres psql -U nexus -d nexusai -c "ALTER USER nexus PASSWORD '<new>'"`, then edit `.env.prod`, then `prod up -d` | a short break while the API, worker and migrate restart |

Never commit `.env.prod`; it is git-ignored and excluded from the image build context.

## Replay failed work

Background tasks that used up their retries are dead-lettered, not lost.

```
# as an org admin
curl -s $API/api/v1/failed-tasks -H "Authorization: Bearer $TOKEN"
curl -s -X POST $API/api/v1/failed-tasks/<id>/replay -H "Authorization: Bearer $TOKEN"
```

- **A failed ingestion** can also be retried per document: `POST /documents/{id}/retry`.
- **A failed ERP submission** is resumed by its owner, `POST /reimbursements/{id}/resume`, or
  with **Retry submission** on the Expenses page. It reuses the same idempotency key, so the ERP
  never records the claim twice.

Fix the cause before replaying (read the task's error type in `failed-tasks` and the matching
log lines by request id); a replay of the same failure only fails again.

## When an alert fires

The alerts are in `infra/observability/prometheus/alerts.yml`; the Grafana dashboards are under
`infra/observability/grafana` (Compose profile `observability`).

| Alert | Likely cause | What to do |
|---|---|---|
| `NexusApiDown` | the API container stopped or failed its health check | `prod ps`, `prod logs api`. If `migrate` failed, fix the migration first. |
| `NexusHighP95Latency` | a slow provider, or the database under load | Check `nexusai_circuit_state` and provider latency in Grafana. Slow queries: `docs/reports/query-plans.md`. |
| `NexusHigh5xxRate` | a dependency down, or a bad release | `prod logs api` by `request_id`; check `/health/ready`. Roll back if it started with a release. |
| `NexusCircuitOpen` | a provider or store is failing; calls are short-circuited | Usually the provider's side: wait, it closes by itself. The degradation matrix in the [reliability report](reports/reliability-report.md) says what users see meanwhile. |
| `NexusQueueBacklog` | the worker is down or too slow for an upload burst | `prod ps worker`, `prod logs worker`. A burst drains on its own; a stuck worker needs `prod restart worker`. |
| `NexusIngestionFailures` | bad files, or the embedding provider failing | `GET /failed-tasks` for error types. Provider trouble: wait for the circuit to close, then replay. |
| `NexusWorkerGaugesStale` | the worker cannot reach Postgres | `prod ps postgres`, `prod logs postgres`; disk space on the host. |
| `NexusQueueDepthUnknown` | Redis is unreachable | `prod ps redis`. Reading and asking keep working (rate limits fail open and log a security event); uploads and workflow submissions are refused until Redis is back ([ADR-0021](adr/0021-rate-limiting-and-redis-failure-policy.md)). |
| `NexusCostSpike` | a traffic burst, or a loop | `GET /usage/cost` by model and day. The daily token caps stop spending regardless; lower them in `.env.prod` if needed. |
| `NexusRepeatedSecurityEvents` | an injection or sign-in attack | `GET /security-events` and `GET /audit-logs`. Disable the account involved; rotate `JWT_SECRET_KEY` if a token may have leaked. |

## Other situations

- **"Temporarily unavailable" on every answer:** a daily provider cap was reached, or the
  provider is down. The cap resets at 00:00 UTC; raise `GEMINI_DAILY_TOKEN_CAP` /
  `JINA_DAILY_TOKEN_CAP` and `prod up -d` if the traffic is legitimate.
- **"Too many sign-in attempts":** the per-address sign-in limit. It clears within a minute.
- **An uploaded document never shows up in answers:** new documents are `NEEDS_REVIEW` until an
  org admin classifies them (`POST /documents/{id}/classification`). Check
  `GET /documents/{id}/status` for `READY`.
- **Someone needs a new password:** there is no reset flow yet. An org admin creates a new
  account for them (`POST /users`).
