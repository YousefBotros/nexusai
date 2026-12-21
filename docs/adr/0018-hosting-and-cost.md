# ADR-0018: Hosting on Google Cloud, and what it costs

- **Status:** Accepted (to be confirmed with the owner at P10-06)
- **Phase:** 10
- **Date:** 2026-12-22
- **Plan reference:** P10-04 (#62); P10-01, P10-02, P10-03 implement it
- **Code:** `infra/terraform/`, `infra/docker/Dockerfile`, `.github/workflows/deploy*.yml`

## Context
NexusAI is a demonstration of an enterprise system, run by one owner who pays for it. It needs
a production-shaped deployment: managed database, secrets, least privilege, staged rollout,
rollback and alerts. It also needs a bill that stays small and predictable, and that drops
close to zero when nobody is using it. Gemini and Jina are already capped per day
(`GEMINI_DAILY_TOKEN_CAP`, `JINA_DAILY_TOKEN_CAP`). This ADR covers the infrastructure.

## Decision

| Concern | Choice | Why |
|---|---|---|
| API, UI, mock ERP | Cloud Run services, request billing, scale to zero | No cost when idle; free tier covers demo traffic |
| Celery worker | Cloud Run worker pool, one instance | ADR-0017 |
| Migrations | Cloud Run job, run by the deploy workflow before new revisions | Same image as the API; a failed migration stops the release |
| Postgres | Cloud SQL for PostgreSQL 16, Enterprise edition, `db-f1-micro`, zonal | Managed backups (7 days, PITR in prod) for the system of record; the smallest tier |
| Redis and Qdrant | One Container-Optimized OS VM (`e2-small` prod, `e2-micro` staging), data on its own disk with daily snapshots | Memorystore's smallest Redis alone costs about three times this VM. Qdrant has no managed offering inside Google Cloud. Neither is the system of record: Redis holds limits, revocations, caches and the Celery queue (ingestion jobs are also in Postgres); Qdrant is an index of documents whose files are in the bucket |
| Uploaded files | Cloud Storage bucket, mounted at `/data/storage` in the API and worker (Cloud Storage FUSE) | Shared across instances without a code change |
| Network | Private VPC per environment; Direct VPC egress for private ranges only; database on private IP; the VM has no public IP | Nothing but the three Cloud Run URLs is reachable from the internet; no Serverless VPC connector to pay for |
| Secrets | Secret Manager; generated ones by Terraform; Gemini and Jina keys added by the owner | Terraform never holds the provider keys |
| Identity | Workload Identity Federation from GitHub; one deployer per environment, bound to its GitHub environment; one runtime account per workload | No keys; production's deployer is reachable only after the approval |
| Images | Artifact Registry, immutable tags, last 10 versions kept | Rollback reach without unbounded storage |
| Region | `us-central1` by default | Tier 1 Cloud Run pricing and the Compute Engine free tier |
| Environments | `staging` and `prod` in one project, separate networks, databases and accounts | One bill and one budget alert. Splitting projects later only changes Terraform variables |

**Costs (list prices, `us-central1`, December 2026, USD per month, running all month).**

| Item | prod | staging |
|---|---|---|
| Cloud SQL `db-f1-micro` + 10 GB SSD + backups | ~10 | ~10 |
| State VM (`e2-small` / `e2-micro`) + 2 × 10 GB balanced disk + snapshots | ~15 | ~9 (the one free-tier e2-micro, if unused elsewhere, takes ~6 off) |
| Worker pool, 1 vCPU, 1 GiB | ~33 | ~33 |
| Cloud NAT (VM image pulls only) | ~1 | ~1 |
| Cloud Run services at demo traffic | ~0 (free tier) | ~0 |
| Secret Manager, Artifact Registry, Cloud Storage, logging, monitoring | ~1 | ~1 |
| **Total** | **~60** | **~54** |

The Cloud Run free tier (per billing account) takes a few dollars off the worker. A **parked**
environment keeps its data and costs about $5 a month in storage. While running, an
environment costs about $0.08 an hour, so a demo day is around $2. Prices change; the budget
alert, not this table, is the source of truth.

**Ways to run it, cheapest first.**
1. **Production only, parked between demos.** Unpark (one `terraform apply`), demo, park
   again. About $5 a month plus about $2 per demo day. The staging step of the pipeline is not
   used.
2. **Production running, staging parked, unparked for releases.** About $65 a month.
3. **Both running.** About $115 a month.

The owner picks one at P10-06. Terraform supports all three with the same code.

**Budget.** A billing budget (default 60 USD, in the billing account's own currency) emails the
owner at 50%, 90% and 100% of actual spend and at 100% of forecast spend. A budget does not
stop spending. The hard bounds are the provider token caps, `api_max_instances` (3), the UI's
single instance and the worker's single instance.

## Consequences
- **The UI runs one instance.** Its sessions are in process memory. Scaling to zero signs
  everyone out after an idle period; `ui_min_instances = 1` avoids that for about $8 a month.
  A shared session store would remove the limit, and is not needed at this scale.
- **The state VM is a single point of failure for Redis and Qdrant.** When it is down, the
  API's documented degradation applies (ADR-0021 and the Phase 9 matrix): reads and chat stay
  up and uploads are refused while Redis is out; while Qdrant is out, answers get a 503 and
  readiness fails. COS updates itself, and the data disk survives VM replacement. Moving to Memorystore and
  a managed Qdrant later is a change of two URLs and two secrets.
- **Cloud SQL `db-f1-micro` is shared-core** and has no SLA. Moving to a dedicated-core tier
  is one variable (`db_tier`) and a restart.
- **Uploads on FUSE** are not a POSIX file system. `LocalObjectStorage` writes each upload once
  to a temporary file and renames it to a fresh key, then reads it whole. On FUSE that rename is
  a copy and a delete, not atomic. That is safe here because nothing reads a key before its
  database row exists, and nothing appends or locks.
- **Client addresses.** Behind Cloud Run's front end, the API counts sign-in attempts per
  address taken from `X-Forwarded-For` with `TRUSTED_PROXY_HOPS=1` (P10-01). P10-06 confirms
  the hop count against live traffic.
