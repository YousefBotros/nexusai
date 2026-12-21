"""P5-04: sliding-window rate limits per user, organization and route class (ADR-0021, D9)."""

import re
import uuid
from collections.abc import AsyncIterator, Sequence

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.conftest import PASSWORD, Api, Tenant

from nexusai.api.app import create_app
from nexusai.core.config import Settings
from nexusai.core.constants import API_V1_PREFIX
from nexusai.core.exceptions import ServiceUnavailableError
from nexusai.security import route_policy
from nexusai.security.rate_limit import Decision, Limit
from nexusai.security.route_policy import Budget, RouteClass


@pytest.fixture
def app(settings: Settings, engine: AsyncEngine) -> FastAPI:
    return create_app(settings, engine=engine, readiness_checks={})


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Overrides the shared fixture so a test can reach `app.state`."""
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def acme(api: Api) -> tuple[Tenant, Tenant]:
    admin = await api.register("Acme", "admin@acme.example.com")
    return admin, await api.add_user(admin, "emp@acme.example.com", ["employee"])


def budget(monkeypatch: pytest.MonkeyPatch, cls: RouteClass, *, user: int, org: int) -> None:
    monkeypatch.setitem(route_policy.BUDGETS, cls, Budget(per_user=user, per_org=org))


class DownStore:
    """A rate limiter / revocation list whose Redis is unreachable."""

    async def hit(self, limits: Sequence[Limit]) -> Decision:
        raise ServiceUnavailableError()

    async def is_revoked(self, jti: str) -> bool:
        raise ServiceUnavailableError()

    async def revoke(self, jti: str, ttl_seconds: int) -> None:
        raise ServiceUnavailableError()

    async def aclose(self) -> None:
        return None


async def test_sign_in_attempts_are_limited_per_client_address(
    client: AsyncClient, api: Api
) -> None:
    await api.register("Acme", "admin@acme.example.com")  # the 1st auth-class request
    budget_left = route_policy.BUDGETS[RouteClass.AUTH].per_user - 2  # register + its login
    for _ in range(budget_left):
        resp = await client.post(
            "/api/v1/auth/token", data={"username": "admin@acme.example.com", "password": "nope"}
        )
        assert resp.status_code == 401

    resp = await client.post(
        "/api/v1/auth/token", data={"username": "admin@acme.example.com", "password": PASSWORD}
    )

    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "rate_limited"
    assert int(resp.headers["Retry-After"]) >= 1


async def test_a_user_over_budget_is_limited_and_a_colleague_is_not(
    client: AsyncClient, acme: tuple[Tenant, Tenant], monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, employee = acme
    budget(monkeypatch, RouteClass.READ, user=2, org=100)
    for _ in range(2):
        assert (await client.get("/api/v1/auth/me", headers=employee.headers)).status_code == 200

    assert (await client.get("/api/v1/auth/me", headers=employee.headers)).status_code == 429
    assert (await client.get("/api/v1/auth/me", headers=admin.headers)).status_code == 200


async def test_the_organization_budget_caps_its_users_together(
    client: AsyncClient,
    api: Api,
    acme: tuple[Tenant, Tenant],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin, employee = acme
    outsider = await api.register("Globex", "admin@globex.example.com")
    budget(monkeypatch, RouteClass.READ, user=10, org=3)
    for who in (admin, employee, admin):
        assert (await client.get("/api/v1/auth/me", headers=who.headers)).status_code == 200

    assert (await client.get("/api/v1/auth/me", headers=employee.headers)).status_code == 429
    assert (await client.get("/api/v1/auth/me", headers=outsider.headers)).status_code == 200


async def test_ids_in_the_url_share_one_budget(
    client: AsyncClient, acme: tuple[Tenant, Tenant], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keys use the route template, so varying an id cannot buy a fresh window."""
    _, employee = acme
    budget(monkeypatch, RouteClass.READ, user=2, org=100)
    base = "/api/v1/conversations/"
    ids = ["00000000-0000-0000-0000-00000000000" + str(n) for n in range(3)]
    statuses = [(await client.get(base + i, headers=employee.headers)).status_code for i in ids]

    assert statuses == [404, 404, 429]


async def test_a_forged_token_is_limited_by_address_not_by_the_user_it_names(
    client: AsyncClient, acme: tuple[Tenant, Tenant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, employee = acme
    budget(monkeypatch, RouteClass.READ, user=1, org=100)
    forged = {"Authorization": "Bearer not.a.jwt"}

    assert (await client.get("/api/v1/auth/me", headers=forged)).status_code == 401
    assert (await client.get("/api/v1/auth/me", headers=employee.headers)).status_code == 200


async def test_reads_and_chat_stay_up_when_redis_is_down(
    app: FastAPI, client: AsyncClient, acme: tuple[Tenant, Tenant]
) -> None:
    _, employee = acme
    app.state.rate_limiter = DownStore()
    app.state.revocations = DownStore()

    assert (await client.get("/api/v1/auth/me", headers=employee.headers)).status_code == 200
    assert (await client.get("/api/v1/conversations", headers=employee.headers)).status_code == 200


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/agent/runs"),
        ("POST", "/api/v1/documents"),
        ("POST", "/api/v1/users"),
    ],
)
@pytest.mark.parametrize("down", ["rate_limiter", "revocations"])
async def test_uploads_workflow_submission_and_writes_fail_closed_when_redis_is_down(
    app: FastAPI,
    client: AsyncClient,
    acme: tuple[Tenant, Tenant],
    method: str,
    path: str,
    down: str,
) -> None:
    admin, _ = acme
    setattr(app.state, down, DownStore())

    resp = await client.request(method, path, headers=admin.headers)

    assert resp.status_code == 503


async def test_limits_can_be_switched_off(
    settings: Settings, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(
        settings.model_copy(update={"rate_limit_enabled": False}),
        engine=engine,
        readiness_checks={},
    )
    app.state.rate_limiter = DownStore()  # would fail every request if it were consulted
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post("/api/v1/auth/token", data={"username": "a@b.co", "password": "x"})

    assert resp.status_code == 401


class RecordingLimiter:
    def __init__(self) -> None:
        self.calls = 0

    async def hit(self, limits: Sequence[Limit]) -> Decision:
        self.calls += 1
        return Decision(allowed=True)

    async def aclose(self) -> None:
        return None


async def test_every_v1_operation_passes_through_the_limiter(
    app: FastAPI, client: AsyncClient
) -> None:
    """Driven from the OpenAPI document, so a new route cannot be added without a limit."""
    recorder = RecordingLimiter()
    app.state.rate_limiter = recorder
    operations = [
        (method.upper(), re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path))
        for path, item in app.openapi()["paths"].items()
        if path.startswith(API_V1_PREFIX)
        for method in item
    ]
    assert len(operations) > 20

    for method, path in operations:
        await client.request(method, path)

    assert recorder.calls == len(operations)


async def test_a_fail_open_is_recorded_as_a_security_event(
    app: FastAPI, client: AsyncClient, acme: tuple[Tenant, Tenant]
) -> None:
    admin, employee = acme
    working = (app.state.rate_limiter, app.state.revocations)
    app.state.rate_limiter = app.state.revocations = DownStore()
    await client.get("/api/v1/auth/me", headers=employee.headers)
    app.state.rate_limiter, app.state.revocations = working

    resp = await client.get(
        "/api/v1/security-events",
        headers=admin.headers,
        params={"event_type": "store_unavailable"},
    )

    events = resp.json()["items"]
    assert sorted(e["source"] for e in events) == ["rate_limit", "revocation"]
    assert all(e["user_id"] == str(employee.user_id) for e in events)
    assert all(e["detail"] == {"route_class": "read", "policy": "fail_open"} for e in events)


async def _sign_in_failures(c: AsyncClient, forwarded: list[str]) -> list[int]:
    codes = []
    for value in forwarded:
        resp = await c.post(
            "/api/v1/auth/token",
            data={"username": "nobody@example.com", "password": "nope"},
            headers={"X-Forwarded-For": value},
        )
        codes.append(resp.status_code)
    return codes


async def test_behind_a_proxy_forged_forwarded_entries_do_not_escape_the_sign_in_limit(
    settings: Settings, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P10-01: the attacker varies the part of X-Forwarded-For it controls; the proxy's own
    entry (the last one) stays the same, and so does the bucket."""
    budget(monkeypatch, RouteClass.AUTH, user=3, org=100)
    app = create_app(
        settings.model_copy(update={"trusted_proxy_hops": 1}), engine=engine, readiness_checks={}
    )
    forged = [f"198.51.100.{i}, 203.0.113.7" for i in range(5)]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        codes = await _sign_in_failures(c, forged)

    assert codes == [401, 401, 401, 429, 429]


async def test_behind_a_proxy_different_callers_get_their_own_sign_in_budget(
    settings: Settings, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    budget(monkeypatch, RouteClass.AUTH, user=1, org=100)
    app = create_app(
        settings.model_copy(update={"trusted_proxy_hops": 1}), engine=engine, readiness_checks={}
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        codes = await _sign_in_failures(c, ["203.0.113.7", "203.0.113.8"])

    assert codes == [401, 401]  # without the hop setting, both would share one budget
