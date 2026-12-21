import asyncio
import logging
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from nexusai import __version__
from nexusai.api import health, metrics
from nexusai.api.errors import register_exception_handlers
from nexusai.api.middleware.body_limit import BodySizeLimitMiddleware
from nexusai.api.middleware.request_context import RequestContextMiddleware
from nexusai.api.v1.router import api_router
from nexusai.core.config import Settings, get_settings
from nexusai.core.constants import API_V1_PREFIX
from nexusai.core.health import ReadinessCheck, build_default_checks
from nexusai.core.logging import configure_logging
from nexusai.db.session import create_engine, create_session_factory
from nexusai.observability.budget import configure_provider_budget
from nexusai.observability.errors import init_error_tracking
from nexusai.observability.worker_gauges import worker_gauge_refresher
from nexusai.resilience import configure_resilience
from nexusai.security.rate_limit import InMemoryRateLimiter, RateLimiter, RedisRateLimiter
from nexusai.security.revocation import (
    InMemoryRevocationList,
    RedisRevocationList,
    RevocationList,
)
from nexusai.storage import LocalObjectStorage

OPENAPI_TAGS = [
    {"name": "auth", "description": "Registration, login and the current user."},
    {"name": "users", "description": "User management within the caller's organization."},
    {"name": "audit", "description": "The organization's audit log and security events."},
    {
        "name": "documents",
        "description": "Upload, versions, metadata, ingestion status, and classification.",
    },
    {"name": "agent", "description": "Agent runs, their step events, and approvals."},
    {"name": "health", "description": "Liveness and readiness probes."},
]


def _revocation_list(settings: Settings) -> RevocationList:
    if settings.security_state_backend == "memory":
        return InMemoryRevocationList()
    return RedisRevocationList.from_url(
        settings.redis_url, timeout_s=settings.redis_timeout_seconds
    )


def _rate_limiter(settings: Settings) -> RateLimiter:
    if settings.security_state_backend == "memory":
        return InMemoryRateLimiter()
    return RedisRateLimiter.from_url(settings.redis_url, timeout_s=settings.redis_timeout_seconds)


def create_app(
    settings: Settings | None = None,
    *,
    engine: AsyncEngine | None = None,
    readiness_checks: dict[str, ReadinessCheck] | None = None,
) -> FastAPI:
    """App factory. `engine` / `readiness_checks` can be injected (used by tests)."""
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_logs=settings.log_json)
    init_error_tracking(settings, component="api")
    configure_provider_budget(settings)
    configure_resilience(settings)

    engine = engine or create_engine(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logging.getLogger("nexusai").info("startup", extra={"env": settings.app_env.value})
        # Provider calls run in the loop's default executor (asyncio.to_thread); size it for
        # waiting on the network, not for CPU work.
        asyncio.get_running_loop().set_default_executor(
            ThreadPoolExecutor(
                max_workers=settings.provider_call_threads, thread_name_prefix="provider"
            )
        )
        try:
            async with worker_gauge_refresher(
                app.state.session_factory,
                settings.redis_url,
                settings.worker_gauges_interval_seconds,
            ):
                yield
        finally:
            await app.state.exit_stack.aclose()  # e.g. the agent's checkpointer connection
            await app.state.revocations.aclose()
            await app.state.rate_limiter.aclose()
            await engine.dispose()

    app = FastAPI(
        title="NexusAI",
        version=__version__,
        description="Enterprise intelligence and agentic workflow platform.",
        openapi_tags=OPENAPI_TAGS,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.revocations = _revocation_list(settings)
    app.state.rate_limiter = _rate_limiter(settings)
    app.state.answer_service = None  # built lazily from settings unless a test injects one
    app.state.agent_runs = None  # likewise; see api/v1/agent.py
    app.state.agent_lock = asyncio.Lock()
    app.state.exit_stack = AsyncExitStack()
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)
    app.state.storage = LocalObjectStorage(Path(settings.storage_root))
    app.state.readiness_checks = (
        readiness_checks if readiness_checks is not None else build_default_checks(settings, engine)
    )

    # Added first, so it runs inside the request-id middleware and its 413 carries a request id.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_json_body_bytes)
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(metrics.router)
    app.include_router(api_router, prefix=API_V1_PREFIX)
    return app
