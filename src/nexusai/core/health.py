"""Readiness probes. Each check raises on failure.

Postgres and Qdrant are critical: without them no request can be served, so the instance reports
503 and is taken out of rotation. Redis is not (P9-05): the degradation matrix covers it (caches
bypassed, the limiter per D9, uploads refused), and failing readiness on it would take every
instance out at once for an outage the instances can ride through. It is reported as "degraded".
A check whose name is not listed here is critical: unknown means fail safe.
"""

from collections.abc import Awaitable, Callable

import httpx
import redis.asyncio as aioredis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from nexusai.core.config import Settings

ReadinessCheck = Callable[[], Awaitable[None]]
NON_CRITICAL_CHECKS = frozenset({"redis"})


def build_default_checks(settings: Settings, engine: AsyncEngine) -> dict[str, ReadinessCheck]:
    async def postgres() -> None:
        async with engine.connect() as conn:
            await conn.execute(text("select 1"))

    async def redis() -> None:
        client = aioredis.from_url(settings.redis_url)
        try:
            await client.ping()
        finally:
            await client.aclose()

    async def qdrant() -> None:
        headers = {"api-key": settings.qdrant_api_key} if settings.qdrant_api_key else {}
        async with httpx.AsyncClient(timeout=settings.health_check_timeout_seconds) as client:
            resp = await client.get(f"{settings.qdrant_url.rstrip('/')}/readyz", headers=headers)
            resp.raise_for_status()

    return {"postgres": postgres, "redis": redis, "qdrant": qdrant}
