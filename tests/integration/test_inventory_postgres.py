"""The PostgreSQL side of the inventory, against the real test database.

Proves the snapshot settings the inventory uses, and that a write attempted on the same kind of
transaction is refused by PostgreSQL itself. Skipped unless the test database is PostgreSQL.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from tests.conftest import IS_POSTGRES

from nexusai.core.config import Settings
from nexusai.ops.retrieval_inventory import collect_postgres

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="needs TEST_DATABASE_URL (PostgreSQL)")


def test_the_inventory_reads_inside_a_repeatable_read_read_only_transaction(
    settings: Settings,
) -> None:
    result = asyncio.run(collect_postgres(settings.database_url, timeout_s=5))
    assert result["connection"]["status"] == "verified"
    assert result["connection"]["data"]["isolation"] == "repeatable read"
    assert result["connection"]["data"]["read_only"] == "on"
    data = result["connection"]["data"]
    assert set(data) == {"driver", "database", "server_version", "isolation", "read_only"}
    assert data["database"] == make_url(settings.database_url).database


def test_postgres_refuses_a_write_inside_the_same_transaction_setup(settings: Settings) -> None:
    async def attempt() -> str:
        engine = create_async_engine(settings.database_url, poolclass=NullPool)
        try:
            async with engine.connect() as conn:
                await conn.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                )
                try:
                    await conn.execute(text("CREATE TEMP TABLE inventory_probe (x integer)"))
                except Exception as exc:  # the expected refusal
                    return str(exc)
                return "WRITE SUCCEEDED"
        finally:
            await engine.dispose()

    message = asyncio.run(attempt())
    assert "read-only transaction" in message


def test_an_unreachable_database_is_reported_not_raised(settings: Settings) -> None:
    bad = settings.database_url.replace("localhost", "127.0.0.1")
    unreachable = (
        bad.rsplit("@", 1)[0] + "@127.0.0.1:1/nope"
        if "@" in bad
        else "postgresql+asyncpg://u@127.0.0.1:1/nope"
    )
    result = asyncio.run(collect_postgres(unreachable, timeout_s=2))
    assert result["connection"]["status"] == "unavailable"
