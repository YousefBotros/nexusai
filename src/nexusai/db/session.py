from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from nexusai.core.config import Settings


def _enable_sqlite_fk(dbapi_conn: Any, _record: Any) -> None:
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def create_engine(settings: Settings) -> AsyncEngine:
    url = make_url(settings.database_url)
    kwargs: dict[str, Any] = {"echo": settings.db_echo}
    is_sqlite = url.get_backend_name() == "sqlite"
    if is_sqlite:
        if url.database in (None, "", ":memory:"):
            kwargs.update(poolclass=StaticPool, connect_args={"check_same_thread": False})
    else:
        kwargs.update(
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=settings.db_pool_timeout_seconds,
            pool_recycle=settings.db_pool_recycle_seconds,
            pool_pre_ping=True,
        )
        if settings.db_statement_timeout_ms and url.get_driver_name() == "asyncpg":
            kwargs["connect_args"] = {
                "server_settings": {"statement_timeout": str(settings.db_statement_timeout_ms)}
            }
    engine = create_async_engine(url, **kwargs)
    if is_sqlite:
        event.listen(engine.sync_engine, "connect", _enable_sqlite_fk)
    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def release_connection(session: AsyncSession) -> None:
    """End a read-only transaction so its pooled connection goes back to the pool.

    Call it before slow work that needs no database (a provider call, password hashing, an agent
    run in its own sessions). Otherwise the connection idles in a transaction for that time, and
    the pool, not the CPU, caps how many requests are in flight: the P7-07 load test hit pool
    timeouts at 150 users. Sessions use `expire_on_commit=False`, so loaded objects stay usable.
    Unflushed changes keep the transaction open: committing them is the caller's decision.
    """
    if session.in_transaction() and not (session.new or session.dirty or session.deleted):
        await session.commit()
