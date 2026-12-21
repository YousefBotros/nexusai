"""P5-03: refresh rotation with reuse detection, logout, and the access-token revocation list."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import PASSWORD, Api, Tenant

from nexusai.core.config import Settings
from nexusai.core.exceptions import AuthenticationError, ServiceUnavailableError
from nexusai.db.models.auth import RefreshToken
from nexusai.db.models.user import User
from nexusai.security.revocation import InMemoryRevocationList, RedisRevocationList
from nexusai.services import auth as auth_service

ME = "/api/v1/auth/me"


async def login(client: AsyncClient, email: str) -> dict[str, Any]:
    resp = await client.post("/api/v1/auth/token", data={"username": email, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()
    return data


async def refresh(client: AsyncClient, token: str) -> Any:
    return await client.post("/api/v1/auth/refresh", json={"refresh_token": token})


def bearer(pair: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {pair['access_token']}"}


@pytest.fixture
async def admin(api: Api) -> Tenant:
    return await api.register("Acme", "admin@acme.example.com")


async def test_login_returns_a_refresh_token_with_its_lifetime(
    client: AsyncClient, admin: Tenant, settings: Settings
) -> None:
    pair = await login(client, admin.email)

    assert pair["refresh_token"]
    assert pair["refresh_expires_in"] == settings.jwt_refresh_ttl_days * 86400


async def test_a_refresh_returns_a_new_pair_that_works(client: AsyncClient, admin: Tenant) -> None:
    first = await login(client, admin.email)

    resp = await refresh(client, first["refresh_token"])

    assert resp.status_code == 200
    second = resp.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert second["access_token"] != first["access_token"]
    assert (await client.get(ME, headers=bearer(second))).status_code == 200


async def test_reusing_a_spent_refresh_token_revokes_the_whole_family(
    client: AsyncClient, admin: Tenant
) -> None:
    first = await login(client, admin.email)
    second = (await refresh(client, first["refresh_token"])).json()

    replay = await refresh(client, first["refresh_token"])

    assert replay.status_code == 401
    assert (await refresh(client, second["refresh_token"])).status_code == 401
    assert (await client.get(ME, headers=bearer(second))).status_code == 401
    assert (await client.get(ME, headers=bearer(first))).status_code == 401


async def test_reuse_in_one_family_leaves_other_sessions_alive(
    client: AsyncClient, admin: Tenant
) -> None:
    other_device = await login(client, admin.email)
    first = await login(client, admin.email)
    await refresh(client, first["refresh_token"])

    await refresh(client, first["refresh_token"])  # reuse

    assert (await client.get(ME, headers=bearer(other_device))).status_code == 200
    assert (await refresh(client, other_device["refresh_token"])).status_code == 200


@pytest.mark.parametrize("token", ["not-a-token", "x" * 43])
async def test_an_unknown_refresh_token_is_401(
    client: AsyncClient, admin: Tenant, token: str
) -> None:
    assert (await refresh(client, token)).status_code == 401


async def test_an_access_token_is_not_accepted_as_a_refresh_token(
    client: AsyncClient, admin: Tenant
) -> None:
    pair = await login(client, admin.email)

    assert (await refresh(client, pair["access_token"])).status_code == 401


async def test_a_deactivated_user_cannot_refresh(
    client: AsyncClient, session: AsyncSession, admin: Tenant
) -> None:
    pair = await login(client, admin.email)
    await session.execute(update(User).where(User.id == admin.user_id).values(is_active=False))
    await session.commit()

    assert (await refresh(client, pair["refresh_token"])).status_code == 401


async def test_an_expired_refresh_token_is_refused(
    client: AsyncClient, session: AsyncSession, settings: Settings, admin: Tenant
) -> None:
    pair = await login(client, admin.email)
    later = datetime.now(UTC) + timedelta(days=settings.jwt_refresh_ttl_days, seconds=1)

    with pytest.raises(AuthenticationError):
        await auth_service.refresh(
            session,
            settings,
            InMemoryRevocationList(),
            refresh_token=pair["refresh_token"],
            now=later,
        )


async def test_only_a_hash_of_the_refresh_token_is_stored(
    client: AsyncClient, session: AsyncSession, admin: Tenant
) -> None:
    pair = await login(client, admin.email)

    hashes = (await session.scalars(select(RefreshToken.token_hash))).all()

    assert hashes
    assert pair["refresh_token"] not in hashes


async def test_logout_ends_the_access_token_but_not_other_sessions(
    client: AsyncClient, admin: Tenant
) -> None:
    other_device = await login(client, admin.email)
    pair = await login(client, admin.email)

    resp = await client.post("/api/v1/auth/logout", headers=bearer(pair))

    assert resp.status_code == 204
    assert (await client.get(ME, headers=bearer(pair))).status_code == 401
    assert (await client.get(ME, headers=bearer(other_device))).status_code == 200


async def test_logout_with_a_refresh_token_ends_that_family(
    client: AsyncClient, admin: Tenant
) -> None:
    pair = await login(client, admin.email)

    await client.post(
        "/api/v1/auth/logout",
        headers=bearer(pair),
        json={"refresh_token": pair["refresh_token"]},
    )

    assert (await refresh(client, pair["refresh_token"])).status_code == 401


async def test_logout_cannot_revoke_someone_elses_refresh_token(
    client: AsyncClient, api: Api, admin: Tenant
) -> None:
    await api.add_user(admin, "emp@acme.example.com", ["employee"])
    victim = await login(client, "emp@acme.example.com")
    attacker = await login(client, admin.email)

    resp = await client.post(
        "/api/v1/auth/logout",
        headers=bearer(attacker),
        json={"refresh_token": victim["refresh_token"]},
    )

    assert resp.status_code == 204
    assert (await refresh(client, victim["refresh_token"])).status_code == 200


async def test_logout_needs_a_valid_access_token(client: AsyncClient) -> None:
    assert (await client.post("/api/v1/auth/logout")).status_code == 401


class _DownRedis:
    async def exists(self, *_: object) -> int:
        raise RedisConnectionError("down")

    async def set(self, *_: object, **__: object) -> None:
        raise RedisConnectionError("down")


async def test_an_unreachable_revocation_list_fails_closed() -> None:
    revocations = RedisRevocationList(_DownRedis())  # type: ignore[arg-type]

    with pytest.raises(ServiceUnavailableError):
        await revocations.is_revoked("some-jti")
    with pytest.raises(ServiceUnavailableError):
        await revocations.revoke("some-jti", 60)
