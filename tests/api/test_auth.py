import uuid
from datetime import UTC, datetime, timedelta

import jwt
from httpx import AsyncClient
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import PASSWORD, Api

from nexusai.core.config import Settings
from nexusai.db.models.user import User, UserRole
from nexusai.db.repositories.unscoped import RoleRepository


async def test_register_login_and_call_protected_endpoint(api: Api, client: AsyncClient) -> None:
    """Phase 1 exit criterion: a user from Org A can register, log in, call a protected endpoint."""
    a = await api.register("Acme Bank", "Admin@Acme.com")
    resp = await client.get("/api/v1/auth/me", headers=a.headers)
    assert resp.status_code == 200
    me = resp.json()
    assert me["email"] == "admin@acme.com"  # normalized
    assert me["org_id"] == str(a.org_id)
    assert me["roles"] == ["org_admin"]
    assert "password" not in str(me)


async def test_register_response_shape(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "organization_name": "Telco Co.",
            "email": "o@telco.com",
            "password": PASSWORD,
            "full_name": "Olive",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["organization"]["slug"] == "telco-co"
    assert body["user"]["roles"] == ["org_admin"]


async def test_duplicate_email_conflicts(api: Api, client: AsyncClient) -> None:
    await api.register("Org One", "dup@x.com")
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "organization_name": "Org Two",
            "email": "DUP@x.com",
            "password": PASSWORD,
            "full_name": "Dup",
        },
    )
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"


async def test_duplicate_org_name_conflicts(api: Api, client: AsyncClient) -> None:
    await api.register("Same Name", "a@x.com")
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "organization_name": "same  name!",
            "email": "b@x.com",
            "password": PASSWORD,
            "full_name": "B",
        },
    )
    assert resp.status_code == 409


async def test_weak_or_invalid_registration_rejected(client: AsyncClient) -> None:
    base = {"organization_name": "Org", "email": "a@x.com", "password": PASSWORD, "full_name": "A"}
    for patch in ({"password": "short"}, {"email": "not-an-email"}, {"organization_name": "!!"}):
        resp = await client.post("/api/v1/auth/register", json={**base, **patch})
        assert resp.status_code in (400, 422), patch


async def test_wrong_password_and_unknown_user_look_identical(
    api: Api, client: AsyncClient
) -> None:
    await api.register("Org", "real@x.com")
    wrong = await client.post(
        "/api/v1/auth/token", data={"username": "real@x.com", "password": "nope-nope-nope"}
    )
    unknown = await client.post(
        "/api/v1/auth/token", data={"username": "ghost@x.com", "password": "nope-nope-nope"}
    )
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["error"]["message"] == unknown.json()["error"]["message"]
    assert wrong.headers["www-authenticate"] == "Bearer"


async def test_protected_endpoint_requires_token(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/auth/me")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthenticated"
    assert resp.headers["www-authenticate"] == "Bearer"


async def test_malformed_and_tampered_tokens_rejected(api: Api, client: AsyncClient) -> None:
    t = await api.register("Org", "a@x.com")
    for bad in ("garbage", t.token[:-3] + "abc", t.token + "x"):
        resp = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {bad}"})
        assert resp.status_code == 401, bad


async def test_expired_token_rejected(api: Api, client: AsyncClient, settings: Settings) -> None:
    t = await api.register("Org", "a@x.com")
    now = datetime.now(UTC)
    expired = jwt.encode(
        {
            "iss": settings.jwt_issuer,
            "sub": str(t.user_id),
            "org_id": str(t.org_id),
            "roles": ["org_admin"],
            "iat": now - timedelta(hours=2),
            "exp": now - timedelta(hours=1),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    resp = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {expired}"})
    assert resp.status_code == 401


async def test_token_org_claim_must_match_the_users_org(
    api: Api, client: AsyncClient, settings: Settings
) -> None:
    """A validly-signed token claiming org A for a user of org B is rejected."""
    a = await api.register("Org A", "a@x.com")
    b = await api.register("Org B", "b@x.com")
    now = datetime.now(UTC)
    forged = jwt.encode(
        {
            "iss": settings.jwt_issuer,
            "sub": str(b.user_id),
            "org_id": str(a.org_id),
            "roles": ["org_admin"],
            "iat": now,
            "exp": now + timedelta(minutes=5),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    resp = await client.get("/api/v1/users", headers={"Authorization": f"Bearer {forged}"})
    assert resp.status_code == 401


async def test_deactivated_user_loses_access_immediately(
    api: Api, client: AsyncClient, session: AsyncSession
) -> None:
    t = await api.register("Org", "a@x.com")
    assert (await client.get("/api/v1/auth/me", headers=t.headers)).status_code == 200
    await session.execute(update(User).where(User.id == t.user_id).values(is_active=False))
    await session.commit()
    assert (await client.get("/api/v1/auth/me", headers=t.headers)).status_code == 401
    resp = await client.post(
        "/api/v1/auth/token", data={"username": "a@x.com", "password": PASSWORD}
    )
    assert resp.status_code == 401


async def test_token_for_unknown_user_rejected(client: AsyncClient, settings: Settings) -> None:
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "iss": settings.jwt_issuer,
            "sub": str(uuid.uuid4()),
            "org_id": str(uuid.uuid4()),
            "iat": now,
            "exp": now + timedelta(minutes=5),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    resp = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401


async def test_removed_role_takes_effect_immediately(
    api: Api, client: AsyncClient, session: AsyncSession
) -> None:
    t = await api.register("Org", "admin@x.com")

    # The user initially has organization admin access.
    initial = await client.get("/api/v1/users", headers=t.headers)
    assert initial.status_code == 200

    # Remove the user's role assignment.
    await session.execute(
        delete(UserRole).where(
            UserRole.user_id == t.user_id,
            UserRole.org_id == t.org_id,
        )
    )
    await session.commit()

    # The same access token must no longer grant admin access.
    response = await client.get("/api/v1/users", headers=t.headers)
    assert response.status_code == 403


async def test_a_granted_role_takes_effect_on_an_existing_token(
    api: Api, client: AsyncClient, session: AsyncSession
) -> None:
    admin = await api.register("Org", "admin@x.com")
    employee = await api.add_user(admin, "emp@x.com", ["employee"])
    assert (await client.get("/api/v1/users", headers=employee.headers)).status_code == 403

    (auditor,) = await RoleRepository(session).get_by_names(["auditor"])
    session.add(UserRole(user_id=employee.user_id, role_id=auditor.id, org_id=employee.org_id))
    await session.commit()

    resp = await client.get("/api/v1/users", headers=employee.headers)
    assert resp.status_code == 200
    me = await client.get("/api/v1/auth/me", headers=employee.headers)
    assert sorted(me.json()["roles"]) == ["auditor", "employee"]
