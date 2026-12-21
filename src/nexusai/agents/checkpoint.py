"""The LangGraph checkpointer (ADR-0011 decision 1).

Postgres in every real environment, configured from the one `DATABASE_URL`. SQLite databases are
only used by tests; they get an in-memory saver, and any other environment refuses to start
without Postgres so a paused run can never silently live in process memory.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from nexusai.core.config import Environment, Settings


def checkpointer_conninfo(database_url: str) -> str:
    """psycopg wants a plain libpq URL: drop SQLAlchemy's driver suffix."""
    scheme, sep, rest = database_url.partition("://")
    return f"{scheme.split('+', 1)[0]}{sep}{rest}"


@asynccontextmanager
async def open_checkpointer(settings: Settings) -> AsyncIterator[BaseCheckpointSaver[str]]:
    if settings.database_url.startswith("postgresql"):
        conninfo = checkpointer_conninfo(settings.database_url)
        async with AsyncPostgresSaver.from_conn_string(conninfo) as saver:
            await saver.setup()  # idempotent; creates and migrates the checkpoint tables
            yield saver
        return
    if settings.app_env is not Environment.TEST:
        raise RuntimeError("agent runs need a PostgreSQL DATABASE_URL")
    yield InMemorySaver()
