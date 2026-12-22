# ADR-0017: Hosting the Celery worker on Google Cloud

- **Status:** Accepted
- **Phase:** 10
- **Date:** 2026-12-22
- **Plan reference:** P10-04 (#62); P10-03 (#61) implements it
- **Code:** `infra/terraform/environment/services.tf` (`google_cloud_run_v2_worker_pool.worker`),
  `infra/docker/Dockerfile` (target `worker`), `src/nexusai/workers/celery_app.py`

## Context
The API and UI are HTTP services and fit Cloud Run directly. The Celery worker does not:

- It serves no HTTP. A Cloud Run *service* must listen on `$PORT` and is scaled and billed by
  requests, and a worker that receives no requests gets its CPU throttled (request billing) or is
  scaled to zero.
- It also runs **Celery beat** in-process (`--beat`). Beat sends three periodic tasks: the
  ingestion dispatcher every 20 s, and the approval-expiry and stalled-submission sweeps every
  5 min. Two beats would send each of them twice.
- The worker reads uploaded files the API wrote (`STORAGE_ROOT`), so both need the same storage.

Since Phase 9, at-least-once delivery is safe. Tasks are acknowledged late and requeued if
their worker dies (`task_acks_late`, `task_reject_on_worker_lost`, prefetch 1). Ingestion jobs
hold a lease that the dispatcher takes back when it expires. Dispatch uses the job id as the
Celery task id and compare-and-set on the job row. The two sweeps settle each row once. A
duplicate run is therefore a wasted round trip, not a wrong result.

## Options

1. **Cloud Run worker pool.** Cloud Run's resource for non-HTTP, always-running workloads,
   generally available since April 2026, with the Terraform resource
   `google_cloud_run_v2_worker_pool`. Worker pools are scaled manually, have no endpoint, and
   take the same container, secrets, VPC egress and Cloud Storage volumes as services. They
   are billed for each second an instance exists, at a lower rate than services.
2. **Cloud Run service with an HTTP shim**: a small health server next to the worker,
   instance-based billing, minimum and maximum one instance. This works, but it fakes a web
   service to satisfy the platform, and request-driven autoscaling means nothing to a queue
   consumer.
3. **A Compute Engine VM running the worker** (next to Redis and Qdrant, ADR-0018). It is the
   cheapest, but the upload bucket would need gcsfuse installed on the host. Deploys would also
   need SSH from CI, a broader permission than updating a Cloud Run resource, and the worker
   would lose the deploy workflow's digest-pinned rollout.
4. **Replace Celery with Cloud Tasks pushing to the API.** This removes the worker, but it
   rewrites the ingestion pipeline and its recovery logic, which is out of scope for a
   deployment phase.

## Decision
**Option 1: one Cloud Run worker pool per environment, with one instance, running Celery
with beat.**

- **One instance, enforced.** The Terraform variable `worker_instances` accepts only 0 or 1,
  and a Terraform test checks that 2 is refused. The image starts beat only when
  `WORKER_BEAT=1`, so a future second pool for throughput is set without it and cannot add a
  second scheduler.
- **Rollouts may overlap.** During a deploy the old and new instance can run together for a
  few seconds, with two beats. That is the duplicate case above, harmless by construction. A
  task cut off by shutdown is requeued: its message by late acknowledgement, its ingestion job
  by the lease sweep.
- **Same image, same storage.** The worker uses the `worker` target of the shared Dockerfile and
  mounts the upload bucket at `/data/storage` with Cloud Storage FUSE, like the API, so the
  code keeps reading a directory.
- **Size.** 1 vCPU and 1 GiB, set by `worker_cpu` and `worker_memory`, with Celery concurrency
  2. Embedding happens at Jina, so ingestion here is parsing and chunking.
- **Parking.** `parked = true` sets the pool to 0 instances. Uploads made in the meantime stay
  queued in Postgres and are dispatched when it is back.

## Consequences
- The worker is the largest steady cost of an environment: about $30 a month at list price for
  1 vCPU and 1 GiB running all month (ADR-0018). Lowering `worker_cpu` is the first lever if
  the owner wants it smaller; P10-06 checks what sizes the platform accepts.
- The Docker `HEALTHCHECK` (Celery `inspect ping`) works under Compose. Cloud Run worker pools
  do not run it. There, a crashed worker process ends the container and Cloud Run restarts it,
  and the dead-letter gauge and worker dashboard from Phase 9 show a stuck queue.
- Moving to Cloud Tasks (option 4) remains possible later. The idempotency that makes option 1
  safe is the same property option 4 would need.
