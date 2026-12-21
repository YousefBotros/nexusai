"""Celery task entry points.

The database is the only retry scheduler (`ingestion_jobs.next_retry_at`). Celery executes what
the dispatcher sends; it does not retry on its own, so the two schedulers cannot race.
`acks_late` and `reject_on_worker_lost` mean a task whose worker dies is redelivered, and the
database lease decides whether the redelivered run may proceed.
"""

from __future__ import annotations

import asyncio
import uuid

from nexusai.ingestion.runner import dispatch_pending_jobs, process_ingestion_job
from nexusai.workers.celery_app import celery_app, settings

_INGESTION_SOFT_LIMIT = settings.ingestion_task_soft_time_limit_seconds


@celery_app.task(
    name="nexusai.process_ingestion_job",
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=_INGESTION_SOFT_LIMIT,
    time_limit=_INGESTION_SOFT_LIMIT + 60,
)
def process_ingestion_job_task(job_id: str) -> str:
    return asyncio.run(process_ingestion_job(uuid.UUID(job_id)))


@celery_app.task(name="nexusai.dispatch_pending_ingestion_jobs")
def dispatch_pending_ingestion_jobs_task() -> int:
    return asyncio.run(dispatch_pending_jobs())


@celery_app.task(name="nexusai.expire_stale_approvals")
def expire_stale_approvals_task() -> int:
    # Imported here: the agent stack is heavy and only this task needs it.
    from nexusai.agents.factory import expire_stale_approvals

    return asyncio.run(expire_stale_approvals())


@celery_app.task(name="nexusai.recover_stalled_submissions")
def recover_stalled_submissions_task() -> int:
    from nexusai.agents.factory import recover_stalled_submissions

    return asyncio.run(recover_stalled_submissions())
