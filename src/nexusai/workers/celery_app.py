"""Celery application for asynchronous document ingestion."""

import logging
from typing import Any

from celery import Celery
from celery.schedules import schedule
from celery.signals import setup_logging, task_failure, worker_process_init

from nexusai.core.config import get_settings
from nexusai.core.logging import configure_logging
from nexusai.observability.budget import configure_provider_budget
from nexusai.observability.errors import init_error_tracking
from nexusai.resilience import configure_resilience

logger = logging.getLogger(__name__)
settings = get_settings()
celery_app = Celery(
    "nexusai",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["nexusai.workers.tasks"],
)
celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_track_started=True,
    broker_connection_retry_on_startup=False,
    broker_connection_timeout=2,
    task_publish_retry=False,
    # P9-04: no task runs unbounded. Periodic tasks get these defaults; ingestion sets its own.
    task_soft_time_limit=120,
    task_time_limit=150,
    beat_schedule={
        "dispatch-pending-ingestion-jobs": {
            "task": "nexusai.dispatch_pending_ingestion_jobs",
            "schedule": schedule(run_every=20.0),
        },
        # Approvals nobody decided in time (P6-05): settled as expired, runs end as rejected.
        "expire-stale-approvals": {
            "task": "nexusai.expire_stale_approvals",
            "schedule": schedule(run_every=300.0),
        },
        # Submissions whose worker died mid-way (P6-05 review): carried on with the same key.
        "recover-stalled-submissions": {
            "task": "nexusai.recover_stalled_submissions",
            "schedule": schedule(run_every=300.0),
        },
    },
    timezone="UTC",
    enable_utc=True,
)


@setup_logging.connect
def _use_application_logging(**_: Any) -> None:
    """Workers write the same JSON lines, through the same redaction, as the API (P8-01).
    Connecting this signal also stops Celery from installing its own handlers."""
    configure_logging(settings.log_level, json_logs=settings.log_json)


@worker_process_init.connect
def _start_error_tracking(**_: Any) -> None:
    """Each worker process starts Sentry itself (P8-05); a no-op without SENTRY_DSN."""
    init_error_tracking(settings, component="worker")
    configure_provider_budget(settings)
    configure_resilience(settings)


@task_failure.connect
def _log_task_failure(sender: Any = None, exception: BaseException | None = None, **_: Any) -> None:
    """A task that raised (time limit included). Ingestion's own failures are recorded and
    dead-lettered by the runner; this line covers the rest. Exception type only (P8-01)."""
    logger.error(
        "celery task failed",
        extra={
            "task": getattr(sender, "name", "unknown"),
            "error_type": type(exception).__name__ if exception else "unknown",
        },
    )
