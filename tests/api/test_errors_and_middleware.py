import json
import logging

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from nexusai.api.app import create_app
from nexusai.core.exceptions import ConflictError


async def test_request_id_generated_and_echoed(client: AsyncClient) -> None:
    resp = await client.get("/health/live")
    assert len(resp.headers["x-request-id"]) >= 16


async def test_inbound_request_id_is_honored(client: AsyncClient) -> None:
    resp = await client.get("/health/live", headers={"X-Request-ID": "trace-abc.123"})
    assert resp.headers["x-request-id"] == "trace-abc.123"


async def test_unsafe_inbound_request_id_is_replaced(client: AsyncClient) -> None:
    resp = await client.get("/health/live", headers={"X-Request-ID": "bad id\twith spaces"})
    assert resp.headers["x-request-id"] != "bad id\twith spaces"


async def test_error_schema_is_consistent_and_has_request_id(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/auth/me", headers={"X-Request-ID": "rid-1"})
    err = resp.json()["error"]
    assert set(err) >= {"code", "message", "request_id"}
    assert err["request_id"] == "rid-1"


async def test_404_uses_error_schema(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/nope")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"


async def test_validation_error_schema(client: AsyncClient) -> None:
    resp = await client.post("/api/v1/auth/register", json={"email": "x"})
    body = resp.json()["error"]
    assert resp.status_code == 422 and body["code"] == "validation_error"
    assert body["details"] and {"loc", "msg", "type"} <= set(body["details"][0])


async def test_unhandled_exception_returns_500_without_leaking(settings, engine) -> None:  # type: ignore[no-untyped-def]
    app: FastAPI = create_app(settings, engine=engine, readiness_checks={})

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("database password is hunter2")

    @app.get("/conflict")
    async def conflict() -> None:
        raise ConflictError("already there")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        resp = await c.get("/boom")
        assert resp.status_code == 500
        assert resp.json()["error"]["code"] == "internal_error"
        assert "hunter2" not in resp.text
        assert resp.json()["error"]["request_id"]
        assert (await c.get("/conflict")).status_code == 409


async def test_request_log_line_is_structured(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="nexusai.request"):
        await client.get("/health/live", headers={"X-Request-ID": "log-1"})
    rec = next(r for r in caplog.records if r.name == "nexusai.request")
    assert (rec.method, rec.path, rec.status) == ("GET", "/health/live", 200)  # type: ignore[attr-defined]
    assert rec.duration_ms >= 0  # type: ignore[attr-defined]
    from nexusai.core.logging import JsonFormatter

    # formatter output includes extras; request_id contextvar is reset after the request
    assert json.loads(JsonFormatter().format(rec))["path"] == "/health/live"
