from httpx import ASGITransport, AsyncClient

from nexusai.api.app import create_app
from nexusai.core.config import Settings


async def test_live(client: AsyncClient) -> None:
    resp = await client.get("/health/live")
    assert resp.status_code == 200 and resp.json() == {"status": "ok"}


async def _ready(settings: Settings, engine, checks) -> tuple[int, dict]:  # type: ignore[no-untyped-def,type-arg]
    app = create_app(settings, engine=engine, readiness_checks=checks)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.get("/health/ready")
    return resp.status_code, resp.json()


async def test_ready_all_ok(settings, engine) -> None:  # type: ignore[no-untyped-def]
    async def ok() -> None:
        return None

    code, body = await _ready(settings, engine, {"postgres": ok, "redis": ok})
    assert code == 200
    assert body == {"status": "ready", "checks": {"postgres": "ok", "redis": "ok"}}


async def test_ready_reports_failed_dependency(settings, engine) -> None:  # type: ignore[no-untyped-def]
    async def ok() -> None:
        return None

    async def boom() -> None:
        raise ConnectionError("secret-host:6379 refused")

    code, body = await _ready(settings, engine, {"postgres": boom, "redis": ok})
    assert code == 503
    assert body["status"] == "unavailable"
    assert body["checks"] == {"postgres": "fail", "redis": "ok"}
    assert "secret-host" not in str(body)  # no internal details leaked


async def test_redis_down_degrades_but_stays_in_rotation(settings, engine) -> None:  # type: ignore[no-untyped-def]
    """P9-05: the degradation matrix covers Redis, so it must not take the instance out."""

    async def ok() -> None:
        return None

    async def boom() -> None:
        raise ConnectionError("refused")

    checks = {"postgres": ok, "qdrant": ok, "redis": boom}
    code, body = await _ready(settings, engine, checks)
    assert code == 200
    assert body == {
        "status": "degraded",
        "checks": {"postgres": "ok", "qdrant": "ok", "redis": "fail"},
    }


async def test_a_critical_failure_wins_over_a_degraded_one(settings, engine) -> None:  # type: ignore[no-untyped-def]
    async def boom() -> None:
        raise ConnectionError("refused")

    code, body = await _ready(settings, engine, {"qdrant": boom, "redis": boom})
    assert code == 503 and body["status"] == "unavailable"


async def test_an_unknown_check_is_treated_as_critical(settings, engine) -> None:  # type: ignore[no-untyped-def]
    async def boom() -> None:
        raise ConnectionError("refused")

    code, _ = await _ready(settings, engine, {"new_dependency": boom})
    assert code == 503


async def test_ready_times_out_slow_dependency(settings, engine) -> None:  # type: ignore[no-untyped-def]
    import asyncio

    async def slow() -> None:
        await asyncio.sleep(5)

    fast = settings.model_copy(update={"health_check_timeout_seconds": 0.05})
    code, body = await _ready(fast, engine, {"qdrant": slow})
    assert code == 503 and body["checks"] == {"qdrant": "fail"}
