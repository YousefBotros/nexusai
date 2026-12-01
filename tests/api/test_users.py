from httpx import AsyncClient
from tests.conftest import PASSWORD, Api


async def test_users_are_isolated_between_tenants(api: Api, client: AsyncClient) -> None:
    a = await api.register("Org A", "admin@a.com")
    b = await api.register("Org B", "admin@b.com")
    await api.add_user(a, "emp1@a.com", ["employee"])
    await api.add_user(a, "emp2@a.com", ["employee"])
    await api.add_user(b, "emp1@b.com", ["employee"])

    resp_a = await client.get("/api/v1/users", headers=a.headers)
    resp_b = await client.get("/api/v1/users", headers=b.headers)
    emails_a = {u["email"] for u in resp_a.json()["items"]}
    emails_b = {u["email"] for u in resp_b.json()["items"]}
    assert emails_a == {"admin@a.com", "emp1@a.com", "emp2@a.com"}
    assert emails_b == {"admin@b.com", "emp1@b.com"}
    assert resp_a.json()["total"] == 3
    assert {u["org_id"] for u in resp_a.json()["items"]} == {str(a.org_id)}


async def test_list_users_pagination(api: Api, client: AsyncClient) -> None:
    a = await api.register("Org A", "admin@a.com")
    for i in range(4):
        await api.add_user(a, f"u{i}@a.com", ["employee"])
    resp = await client.get("/api/v1/users", params={"page": 2, "size": 2}, headers=a.headers)
    body = resp.json()
    assert (body["page"], body["size"], body["total"], body["pages"]) == (2, 2, 5, 3)
    assert len(body["items"]) == 2


async def test_pagination_bounds_validated(api: Api, client: AsyncClient) -> None:
    a = await api.register("Org A", "admin@a.com")
    for params in ({"size": 1000}, {"size": 0}, {"page": 0}):
        resp = await client.get("/api/v1/users", params=params, headers=a.headers)
        assert resp.status_code == 422, params
        assert resp.json()["error"]["code"] == "validation_error"


async def test_employee_cannot_list_or_create_users(api: Api, client: AsyncClient) -> None:
    a = await api.register("Org A", "admin@a.com")
    emp = await api.add_user(a, "emp@a.com", ["employee"])
    assert (await client.get("/api/v1/users", headers=emp.headers)).status_code == 403
    resp = await client.post(
        "/api/v1/users",
        headers=emp.headers,
        json={"email": "x@a.com", "password": PASSWORD, "full_name": "X"},
    )
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "forbidden"


async def test_auditor_can_list_but_not_create(api: Api, client: AsyncClient) -> None:
    a = await api.register("Org A", "admin@a.com")
    aud = await api.add_user(a, "aud@a.com", ["auditor"])
    assert (await client.get("/api/v1/users", headers=aud.headers)).status_code == 200
    resp = await client.post(
        "/api/v1/users",
        headers=aud.headers,
        json={"email": "x@a.com", "password": PASSWORD, "full_name": "X"},
    )
    assert resp.status_code == 403


async def test_created_user_belongs_to_creators_org_and_can_log_in(
    api: Api, client: AsyncClient
) -> None:
    a = await api.register("Org A", "admin@a.com")
    mgr = await api.add_user(a, "mgr@a.com", ["manager", "employee"])
    me = (await client.get("/api/v1/auth/me", headers=mgr.headers)).json()
    assert me["org_id"] == str(a.org_id)
    assert me["roles"] == ["employee", "manager"]


async def test_create_user_duplicate_email_conflicts(api: Api, client: AsyncClient) -> None:
    a = await api.register("Org A", "admin@a.com")
    b = await api.register("Org B", "admin@b.com")
    await api.add_user(a, "same@x.com", ["employee"])
    resp = await client.post(
        "/api/v1/users",
        headers=b.headers,
        json={"email": "same@x.com", "password": PASSWORD, "full_name": "Dup"},
    )
    assert resp.status_code == 409


async def test_create_user_with_unknown_role_rejected(api: Api, client: AsyncClient) -> None:
    a = await api.register("Org A", "admin@a.com")
    resp = await client.post(
        "/api/v1/users",
        headers=a.headers,
        json={"email": "x@a.com", "password": PASSWORD, "full_name": "X", "roles": ["superuser"]},
    )
    assert resp.status_code == 422


async def test_cannot_assign_another_orgs_department(
    api: Api, client: AsyncClient, session_factory
) -> None:  # type: ignore[no-untyped-def]
    from nexusai.db.models.organization import Department
    from nexusai.db.repositories.department import DepartmentRepository

    a = await api.register("Org A", "admin@a.com")
    b = await api.register("Org B", "admin@b.com")
    async with session_factory() as s:
        dept_b = await DepartmentRepository(s, b.org_id).add(Department(name="HR"))
        await s.commit()
        dept_b_id = dept_b.id
    resp = await client.post(
        "/api/v1/users",
        headers=a.headers,
        json={
            "email": "x@a.com",
            "password": PASSWORD,
            "full_name": "X",
            "department_id": str(dept_b_id),
        },
    )
    assert resp.status_code == 404
