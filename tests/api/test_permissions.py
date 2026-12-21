"""P5-02: endpoints are gated by permissions from the role matrix, re-read on every request."""

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import Api, Tenant

from nexusai.db.models.user import Permission, Role, RolePermission, UserRole


@pytest.fixture
async def org(api: Api, session: AsyncSession) -> dict[str, Tenant]:
    admin = await api.register("Acme", "admin@acme.example.com")
    nobody = await api.add_user(admin, "none@acme.example.com", ["employee"])
    # The users API requires a role, so the role is taken away directly.
    await session.execute(delete(UserRole).where(UserRole.user_id == nobody.user_id))
    await session.commit()
    return {
        "admin": admin,
        "employee": await api.add_user(admin, "emp@acme.example.com", ["employee"]),
        "auditor": await api.add_user(admin, "aud@acme.example.com", ["auditor"]),
        "nobody": nobody,
    }


@pytest.mark.parametrize(
    ("who", "method", "path", "status"),
    [
        ("auditor", "GET", "/api/v1/users", 200),
        ("auditor", "POST", "/api/v1/users", 403),
        ("auditor", "GET", "/api/v1/conversations", 403),
        ("auditor", "POST", "/api/v1/agent/runs", 403),
        ("auditor", "POST", "/api/v1/answers", 403),
        ("employee", "GET", "/api/v1/users", 403),
        ("employee", "GET", "/api/v1/documents", 403),
        ("employee", "GET", "/api/v1/approvals", 403),
        ("employee", "GET", "/api/v1/conversations", 200),
        ("nobody", "GET", "/api/v1/conversations", 403),
        ("nobody", "POST", "/api/v1/agent/runs", 403),
    ],
)
async def test_each_role_reaches_only_what_its_permissions_allow(
    client: AsyncClient,
    org: dict[str, Tenant],
    who: str,
    method: str,
    path: str,
    status: int,
) -> None:
    body = {"message": "hi"} if path.endswith("/agent/runs") else {"question": "hi"}
    json = body if method == "POST" and not path.endswith("/users") else None
    if path.endswith("/users") and method == "POST":
        json = {"email": "x@acme.example.com", "password": "x" * 12, "full_name": "X", "roles": []}

    resp = await client.request(method, path, headers=org[who].headers, json=json)

    assert resp.status_code == status, resp.text


async def test_removing_a_permission_from_a_role_takes_effect_on_the_next_request(
    client: AsyncClient, session: AsyncSession, org: dict[str, Tenant]
) -> None:
    employee = org["employee"]
    assert (await client.get("/api/v1/conversations", headers=employee.headers)).status_code == 200

    role_id = (await session.scalars(select(Role.id).where(Role.name == "employee"))).one()
    perm_id = (
        await session.scalars(select(Permission.id).where(Permission.name == "chat:use"))
    ).one()
    await session.execute(
        delete(RolePermission).where(
            RolePermission.role_id == role_id, RolePermission.permission_id == perm_id
        )
    )
    await session.commit()

    assert (await client.get("/api/v1/conversations", headers=employee.headers)).status_code == 403
