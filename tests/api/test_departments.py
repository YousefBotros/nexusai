"""P10-05: org admins create departments through the API.

A deployed environment runs with APP_ENV=prod, where demo seeding is refused, and every upload
names a department: without this endpoint a newly registered organization could never upload.
"""

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import Api

from nexusai.db.models.audit import AuditLog


async def test_an_org_admin_creates_a_department_that_members_then_see(
    api: Api, client: AsyncClient
) -> None:
    admin = await api.register("Org A", "admin@a.com")
    employee = await api.add_user(admin, "emp@a.com", ["employee"])

    resp = await client.post("/api/v1/departments", headers=admin.headers, json={"name": "Finance"})

    assert resp.status_code == 201
    created = resp.json()
    assert created["name"] == "Finance"
    listed = await client.get("/api/v1/departments", headers=employee.headers)
    assert listed.json() == [created]


async def test_the_name_is_trimmed(api: Api, client: AsyncClient) -> None:
    admin = await api.register("Org A", "admin@a.com")

    resp = await client.post("/api/v1/departments", headers=admin.headers, json={"name": "  HR "})

    assert resp.json()["name"] == "HR"


async def test_a_duplicate_name_in_the_same_org_is_a_conflict(
    api: Api, client: AsyncClient
) -> None:
    admin = await api.register("Org A", "admin@a.com")
    await client.post("/api/v1/departments", headers=admin.headers, json={"name": "IT"})

    again = await client.post("/api/v1/departments", headers=admin.headers, json={"name": "IT"})

    assert again.status_code == 409


async def test_the_same_name_in_another_org_is_independent(api: Api, client: AsyncClient) -> None:
    a = await api.register("Org A", "admin@a.com")
    b = await api.register("Org B", "admin@b.com")
    await client.post("/api/v1/departments", headers=a.headers, json={"name": "IT"})

    resp = await client.post("/api/v1/departments", headers=b.headers, json={"name": "IT"})

    assert resp.status_code == 201
    seen_by_a = await client.get("/api/v1/departments", headers=a.headers)
    assert [d["id"] for d in seen_by_a.json()] != [resp.json()["id"]]
    assert len(seen_by_a.json()) == 1


async def test_only_org_admins_create_departments(api: Api, client: AsyncClient) -> None:
    admin = await api.register("Org A", "admin@a.com")
    for role in ["employee", "manager", "dept_admin", "auditor"]:
        who = await api.add_user(admin, f"{role}@a.com", [role])

        resp = await client.post("/api/v1/departments", headers=who.headers, json={"name": role})

        assert resp.status_code == 403, role
    assert (await client.get("/api/v1/departments", headers=admin.headers)).json() == []


async def test_the_body_cannot_name_an_organization(api: Api, client: AsyncClient) -> None:
    a = await api.register("Org A", "admin@a.com")
    b = await api.register("Org B", "admin@b.com")

    resp = await client.post(
        "/api/v1/departments",
        headers=a.headers,
        json={"name": "Sneaky", "org_id": str(b.org_id)},
    )

    assert resp.status_code == 422
    assert (await client.get("/api/v1/departments", headers=b.headers)).json() == []


async def test_a_blank_name_is_rejected(api: Api, client: AsyncClient) -> None:
    admin = await api.register("Org A", "admin@a.com")

    resp = await client.post("/api/v1/departments", headers=admin.headers, json={"name": "   "})

    assert resp.status_code == 422


async def test_creating_a_department_is_audited(
    api: Api, client: AsyncClient, session: AsyncSession
) -> None:
    admin = await api.register("Org A", "admin@a.com")

    resp = await client.post("/api/v1/departments", headers=admin.headers, json={"name": "Legal"})

    entry = (
        await session.scalars(select(AuditLog).where(AuditLog.action == "department.created"))
    ).one()
    assert (entry.org_id, entry.actor_user_id) == (admin.org_id, admin.user_id)
    assert str(entry.resource_id) == resp.json()["id"]
