"""Run the real Alembic migrations on Postgres (they use Postgres-specific DDL)."""

import asyncio
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from tests.conftest import IS_POSTGRES, TEST_DATABASE_URL

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not IS_POSTGRES, reason="needs TEST_DATABASE_URL=postgresql+asyncpg://..."),
]

ROOT = Path(__file__).resolve().parents[2]


def _reset_schema() -> None:
    async def run() -> None:
        engine = create_async_engine(TEST_DATABASE_URL)
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await engine.dispose()

    asyncio.run(run())


def _config() -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL.replace("%", "%%"))
    return cfg


def test_upgrade_check_downgrade_cycle() -> None:
    cfg = _config()
    _reset_schema()
    try:
        command.upgrade(cfg, "head")
        command.check(cfg)  # raises if models drifted from migrations
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
    finally:
        _reset_schema()


def test_roles_are_seeded_by_migration() -> None:
    cfg = _config()
    _reset_schema()
    try:
        command.upgrade(cfg, "head")

        async def names() -> set[str]:
            engine = create_async_engine(TEST_DATABASE_URL)
            async with engine.connect() as conn:
                rows = (await conn.execute(text("select name from roles"))).scalars().all()
            await engine.dispose()
            return set(rows)

        assert asyncio.run(names()) == {"employee", "manager", "dept_admin", "org_admin", "auditor"}
    finally:
        _reset_schema()
