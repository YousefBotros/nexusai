"""Row-locking behaviour that only PostgreSQL can demonstrate: SKIP LOCKED and FOR UPDATE.

Skipped unless TEST_DATABASE_URL points at PostgreSQL (see the Makefile `test-all` target).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.conftest import IS_POSTGRES
from tests.unit.ingestion.test_runner import World

from nexusai.core.config import Settings
from nexusai.ingestion.runner import LeaseLost, _claim_job, _set_stage

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="needs TEST_DATABASE_URL (Postgres)")


@pytest.fixture
async def pg_world(settings: Settings, engine: AsyncEngine) -> World:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    w = World(settings, factory)
    await w.setup()
    return w


async def _claim(world: World, job_id: uuid.UUID, worker: str):  # type: ignore[no-untyped-def]
    async with world.factory() as session:
        return await _claim_job(session, job_id, world.settings, worker)


async def test_two_workers_racing_for_a_queued_job_produce_exactly_one_claim(
    pg_world: World,
) -> None:
    v = await pg_world.version(1, status="QUEUED", current=False)
    job = await pg_world.job(v)
    results = await asyncio.gather(*(_claim(pg_world, job.id, f"w{i}") for i in range(8)))
    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    stored = await pg_world.reload_job(job.id)
    assert stored.attempts == 1 and stored.lease_owner == winners[0].job.lease_owner


async def test_two_workers_reclaiming_an_expired_lease_produce_exactly_one_claim(
    pg_world: World,
) -> None:
    v = await pg_world.version(1, status="PROCESSING", current=False)
    job = await pg_world.job(
        v,
        status="RUNNING",
        lease_owner="crashed",
        attempts=1,
        lease_expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    results = await asyncio.gather(*(_claim(pg_world, job.id, f"w{i}") for i in range(6)))
    assert sum(r is not None for r in results) == 1
    assert (await pg_world.reload_job(job.id)).attempts == 2


async def test_a_stale_worker_is_fenced_out_on_postgres(pg_world: World) -> None:
    v = await pg_world.version(1, status="PROCESSING", current=False)
    job = await pg_world.job(
        v,
        status="RUNNING",
        lease_owner="current",
        attempts=1,
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        stage="embed",
    )
    with pytest.raises(LeaseLost):
        await _set_stage(pg_world.factory, job.id, "stale", "qdrant_upsert", 60)
    assert (await pg_world.reload_job(job.id)).stage == "embed"


async def test_attempt_exhaustion_is_decided_once_under_contention(pg_world: World) -> None:
    v = await pg_world.version(1, status="QUEUED", current=False)
    job = await pg_world.job(v, attempts=3, max_attempts=3)
    await asyncio.gather(*(_claim(pg_world, job.id, f"w{i}") for i in range(4)))
    stored = await pg_world.reload_job(job.id)
    assert stored.status == "FAILED" and stored.attempts == 3


async def test_unique_active_job_constraint_holds_under_concurrent_inserts(pg_world: World) -> None:
    from sqlalchemy.exc import IntegrityError

    v = await pg_world.version(1, status="QUEUED", current=False)
    await pg_world.job(v)

    async def insert_duplicate() -> bool:
        try:
            await pg_world.job(v)
            return True
        except IntegrityError:
            return False

    outcomes = await asyncio.gather(*(insert_duplicate() for _ in range(4)))
    assert outcomes.count(True) == 0  # the partial unique index refuses every second active job
