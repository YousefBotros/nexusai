"""P5-08: abuse of the authentication, input and rate-limit layers.

Malformed, forged, expired and replayed tokens; refresh-token replay; oversized input; and the
usual ways to dodge a rate limiter. Every case must fail closed with the documented status.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from nexusai.core.config import Settings
from nexusai.security import route_policy
from nexusai.security.rate_limit import InMemoryRateLimiter
from nexusai.security.route_policy import Budget, RouteClass
from tests.conftest import PASSWORD
from tests.security.world import World

ME = "/api/v1/auth/me"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def signed(settings: Settings, **overrides: Any) -> str:
    """A token signed with the real key; overrides replace or (with None) remove claims."""
    now = datetime.now(UTC)
    claims: dict[str, Any] = {
        "iss": settings.jwt_issuer,
        "sub": str(uuid.uuid4()),
        "org_id": str(uuid.uuid4()),
        "iat": now,
        "exp": now + timedelta(minutes=5),
        "jti": uuid.uuid4().hex,
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def _b64(data: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def _with_payload(token: str, **changes: Any) -> str:
    """Rewrite the payload but keep the original signature (a tampering attempt)."""
    header, payload, signature = token.split(".")
    data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    data.update(changes)
    return f"{header}.{_b64(data)}.{signature}"


async def login(http: AsyncClient, email: str) -> dict[str, Any]:
    resp = await http.post("/api/v1/auth/token", data={"username": email, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    pair: dict[str, Any] = resp.json()
    return pair


# --- tokens -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "make",
    [
        lambda s, w: "garbage",
        lambda s, w: "a.b.c",
        lambda s, w: (
            _b64({"alg": "none", "typ": "JWT"})
            + "."
            + _b64(
                {"sub": str(w.acme["org_admin"].user_id), "org_id": str(w.acme["org_admin"].org_id)}
            )
            + "."
        ),
        lambda s, w: jwt.encode(
            {"sub": str(w.acme["org_admin"].user_id), "iss": s.jwt_issuer},
            "a-different-secret-0123456789-abcdef",
            algorithm="HS256",
        ),
        lambda s, w: signed(s, iss="someone-else"),
        lambda s, w: signed(s, jti=None),
        lambda s, w: signed(s, exp=None),
        lambda s, w: signed(s, sub="not-a-uuid"),
        lambda s, w: signed(s, exp=datetime.now(UTC) - timedelta(seconds=1)),
        # A real user in the wrong organization: the claimed tenant must match the user's own.
        lambda s, w: signed(
            s, sub=str(w.acme["employee"].user_id), org_id=str(w.globex["org_admin"].org_id)
        ),
        lambda s, w: _with_payload(w.acme["employee"].token, sub=str(w.acme["org_admin"].user_id)),
    ],
    ids=[
        "garbage",
        "three-empty-parts",
        "alg-none",
        "wrong-key",
        "wrong-issuer",
        "no-jti",
        "no-exp",
        "bad-subject",
        "expired",
        "other-org-claim",
        "tampered-payload",
    ],
)
async def test_a_bad_token_is_401(
    http: AsyncClient, world: World, settings: Settings, make: Any
) -> None:
    resp = await http.get(ME, headers=bearer(make(settings, world)))

    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthenticated"


async def test_a_token_replayed_after_logout_is_401(http: AsyncClient, world: World) -> None:
    pair = await login(http, "employee@acme.example.com")
    await http.post("/api/v1/auth/logout", headers=bearer(pair["access_token"]))

    resp = await http.get(ME, headers=bearer(pair["access_token"]))

    assert resp.status_code == 401


async def test_a_replayed_refresh_token_ends_the_session_it_was_stolen_from(
    http: AsyncClient, world: World
) -> None:
    stolen = await login(http, "employee@acme.example.com")
    victim = (
        await http.post("/api/v1/auth/refresh", json={"refresh_token": stolen["refresh_token"]})
    ).json()

    replay = await http.post(
        "/api/v1/auth/refresh", json={"refresh_token": stolen["refresh_token"]}
    )

    assert replay.status_code == 401
    assert (await http.get(ME, headers=bearer(victim["access_token"]))).status_code == 401
    after = await http.post("/api/v1/auth/refresh", json={"refresh_token": victim["refresh_token"]})
    assert after.status_code == 401


async def test_a_refresh_token_cannot_be_used_as_an_access_token(
    http: AsyncClient, world: World
) -> None:
    pair = await login(http, "employee@acme.example.com")

    assert (await http.get(ME, headers=bearer(pair["refresh_token"]))).status_code == 401


# --- oversized input ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/v1/answers", {"question": "x" * 1001}),
        ("/api/v1/agent/runs", {"message": "x" * 2001}),
        ("/api/v1/auth/refresh", {"refresh_token": "x" * 513}),
    ],
)
async def test_fields_over_their_limit_are_422(
    http: AsyncClient, world: World, path: str, body: dict[str, str]
) -> None:
    resp = await http.post(path, headers=world.acme["employee"].headers, json=body)

    assert resp.status_code == 422


async def test_a_huge_json_body_is_refused_before_it_is_read(
    http: AsyncClient, world: World, settings: Settings
) -> None:
    body = json.dumps({"question": "x" * (settings.max_json_body_bytes + 1)})

    resp = await http.post(
        "/api/v1/answers",
        headers={**world.acme["employee"].headers, "Content-Type": "application/json"},
        content=body,
    )

    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "payload_too_large"


async def test_a_huge_body_without_a_declared_length_is_cut_off(
    http: AsyncClient, world: World, settings: Settings
) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield b'{"question": "'
        for _ in range(settings.max_json_body_bytes // 1024 + 2):
            yield b"x" * 1024
        yield b'"}'

    resp = await http.post(
        "/api/v1/answers",
        headers={**world.acme["employee"].headers, "Content-Type": "application/json"},
        content=chunks(),
    )

    assert resp.status_code == 413


# Uploads have their own cap; see tests/integration/test_document_api.py (413 before storage).


# --- rate-limit bypass --------------------------------------------------------------------


@pytest.fixture
def fresh_limits(app: FastAPI, world: World) -> None:
    """Setting up the world used up part of the budgets; start these tests from zero."""
    app.state.rate_limiter = InMemoryRateLimiter()


@pytest.mark.usefixtures("fresh_limits")
async def test_spoofed_forwarding_headers_do_not_reset_the_sign_in_budget(
    http: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(route_policy.BUDGETS, RouteClass.AUTH, Budget(per_user=3, per_org=3))
    statuses = []
    for i in range(4):
        resp = await http.post(
            "/api/v1/auth/token",
            headers={"X-Forwarded-For": f"10.0.0.{i}", "X-Real-IP": f"10.0.1.{i}"},
            data={"username": "employee@acme.example.com", "password": "wrong-password"},
        )
        statuses.append(resp.status_code)

    assert statuses == [401, 401, 401, 429]


@pytest.mark.usefixtures("fresh_limits")
async def test_guessing_other_accounts_shares_one_budget_per_address(
    http: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(route_policy.BUDGETS, RouteClass.AUTH, Budget(per_user=2, per_org=2))
    statuses = [
        (
            await http.post(
                "/api/v1/auth/token", data={"username": f"{role}@acme.example.com", "password": "x"}
            )
        ).status_code
        for role in ("employee", "manager", "auditor")
    ]

    assert statuses == [401, 401, 429]


@pytest.mark.usefixtures("fresh_limits")
async def test_a_fresh_token_for_the_same_user_does_not_reset_their_budget(
    http: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(route_policy.BUDGETS, RouteClass.READ, Budget(per_user=2, per_org=100))
    first = world.acme["employee"].headers
    for _ in range(2):
        assert (await http.get(ME, headers=first)).status_code == 200
    fresh = await login(http, "employee@acme.example.com")

    resp = await http.get(ME, headers=bearer(fresh["access_token"]))

    assert resp.status_code == 429
