import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("nexusai.health")
router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live", summary="Liveness: the process is up")
async def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready", summary="Readiness: critical dependencies reachable")
async def ready(request: Request) -> JSONResponse:
    checks = request.app.state.readiness_checks
    timeout: float = request.app.state.settings.health_check_timeout_seconds

    async def run(name: str) -> tuple[str, str | None]:
        try:
            await asyncio.wait_for(checks[name](), timeout)
            return name, None
        except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
            logger.warning(
                "readiness check failed", extra={"check": name, "error": type(exc).__name__}
            )
            return name, type(exc).__name__

    results = await asyncio.gather(*(run(n) for n in checks))
    body: dict[str, Any] = {
        "status": "ready" if all(err is None for _, err in results) else "unavailable",
        "checks": {n: ("ok" if err is None else "fail") for n, err in results},
    }
    return JSONResponse(body, status_code=200 if body["status"] == "ready" else 503)
