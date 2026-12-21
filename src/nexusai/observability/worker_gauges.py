"""Read the worker-side gauges (queue depth, ingestion jobs) from Redis and Postgres (P8-03).

The Celery workers are separate processes that Prometheus does not scrape. Their backlog and
failures are visible in shared state, so the API process reads that state on a timer and exports
it. The figures are counts across all organizations, never rows: operations need the backlog,
not whose documents are in it. The ingestion dispatcher already queries jobs this way.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.core.constants import JobStatus
from nexusai.db.models.document import IngestionJob
from nexusai.db.models.failed_task import FailedTask, FailedTaskStatus
from nexusai.observability.metrics import FAILED_TASKS_DEAD, set_worker_gauges

logger = logging.getLogger(__name__)

CELERY_QUEUE = "celery"  # Celery's default queue name; tasks do not set another
RECENT = timedelta(minutes=15)


async def read_worker_gauges(
    session_factory: async_sessionmaker[AsyncSession], redis: Redis | None
) -> None:
    queue_depth: int | None = None
    if redis is not None:
        try:
            queue_depth = int(await redis.llen(CELERY_QUEUE))
        except Exception as exc:  # the broker being down must not stop the DB figures
            logger.warning("queue depth unavailable", extra={"error_type": type(exc).__name__})
    async with session_factory() as session:
        counts = dict(
            (
                await session.execute(
                    select(IngestionJob.status, func.count()).group_by(IngestionJob.status)
                )
            ).all()
        )
        failed_recent = (
            await session.execute(
                select(func.count()).where(
                    IngestionJob.status == JobStatus.FAILED.value,
                    IngestionJob.updated_at >= datetime.now(UTC) - RECENT,
                )
            )
        ).scalar_one()
        dead = (
            await session.execute(
                select(func.count()).where(FailedTask.status == FailedTaskStatus.DEAD.value)
            )
        ).scalar_one()
    FAILED_TASKS_DEAD.set(int(dead))
    set_worker_gauges(
        queue_depth=queue_depth,
        jobs_by_status={s.value: int(counts.get(s.value, 0)) for s in JobStatus},
        failed_recent=int(failed_recent),
    )


async def refresh_forever(
    session_factory: async_sessionmaker[AsyncSession], redis: Redis | None, interval_s: float
) -> None:
    while True:
        try:
            await read_worker_gauges(session_factory, redis)
        except Exception as exc:  # logged and retried; the timestamp gauge shows staleness
            logger.warning("worker gauges not refreshed", extra={"error_type": type(exc).__name__})
        await asyncio.sleep(interval_s)


@contextlib.asynccontextmanager
async def worker_gauge_refresher(
    session_factory: async_sessionmaker[AsyncSession], redis_url: str | None, interval_s: float
) -> AsyncIterator[None]:
    """Runs the refresher for the life of the app; interval 0 turns it off."""
    if interval_s <= 0:
        yield
        return
    redis = Redis.from_url(redis_url) if redis_url else None
    task = asyncio.create_task(refresh_forever(session_factory, redis, interval_s))
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        if redis is not None:
            await redis.aclose()
