"""P9-05: every pooled Postgres connection carries the statement timeout. Skipped on SQLite."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from tests.conftest import IS_POSTGRES

from nexusai.core.config import Settings
from nexusai.db.session import create_engine

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="needs TEST_DATABASE_URL (PostgreSQL)")


async def test_connections_carry_the_configured_statement_timeout(settings: Settings) -> None:
    engine = create_engine(settings.model_copy(update={"db_statement_timeout_ms": 1234}))
    try:
        async with engine.connect() as conn:
            assert (await conn.execute(text("SHOW statement_timeout"))).scalar_one() == "1234ms"
    finally:
        await engine.dispose()


async def test_a_runaway_statement_is_cancelled_by_the_server(settings: Settings) -> None:
    engine = create_engine(settings.model_copy(update={"db_statement_timeout_ms": 100}))
    try:
        async with engine.connect() as conn:
            with pytest.raises(DBAPIError, match="statement timeout"):
                await conn.execute(text("SELECT pg_sleep(2)"))
    finally:
        await engine.dispose()


async def test_zero_turns_the_timeout_off(settings: Settings) -> None:
    engine = create_engine(settings.model_copy(update={"db_statement_timeout_ms": 0}))
    try:
        async with engine.connect() as conn:
            assert (await conn.execute(text("SHOW statement_timeout"))).scalar_one() == "0"
    finally:
        await engine.dispose()
