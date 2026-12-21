"""P5-05: auth and permission events are audited, and GET /audit-logs reads them (org-scoped)."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import PASSWORD, Api, Tenant

from nexusai.db.models.audit import AuditLog

URL = "/api/v1/audit-logs"


@pytest.fixture
async def acme(api: Api) -> dict[str, Tenant]:
    admin = await api.register("Acme", "admin@acme.example.com")
    return {
        "admin": admin,
        "auditor": await api.add_user(admin, "aud@acme.example.com", ["auditor"]),
        "employee": await api.add_user(admin, "emp@acme.example.com", ["employee"]),
    }


async def entries(client: AsyncClient, who: Tenant, **params: str) -> list[dict[str, Any]]:
    resp = await client.get(URL, headers=who.headers, params={"size": "100", **params})
    assert resp.status_code == 200, resp.text
    items: list[dict[str, Any]] = resp.json()["items"]
    return items


async def login(client: AsyncClient, email: str, password: str = PASSWORD) -> Any:
    return await client.post("/api/v1/auth/token", data={"username": email, "password": password})


@pytest.mark.parametrize(("who", "status"), [("admin", 200), ("auditor", 200), ("employee", 403)])
async def test_only_audit_readers_may_read_the_log(
    client: AsyncClient, acme: dict[str, Tenant], who: str, status: int
) -> None:
    assert (await client.get(URL, headers=acme[who].headers)).status_code == status


async def test_registration_and_user_creation_are_recorded_with_the_roles_granted(
    client: AsyncClient, acme: dict[str, Tenant]
) -> None:
    admin, auditor = acme["admin"], acme["auditor"]

    registered = await entries(client, auditor, action="organization.registered")
    created = await entries(
        client, auditor, action="user.created", resource_id=str(auditor.user_id)
    )

    assert [e["resource_id"] for e in registered] == [str(admin.org_id)]
    (grant,) = created
    assert grant["actor_user_id"] == str(admin.user_id)
    assert grant["detail"]["roles"] == ["auditor"]


async def test_a_successful_login_is_recorded_against_the_user(
    client: AsyncClient, acme: dict[str, Tenant]
) -> None:
    employee = acme["employee"]

    logins = await entries(
        client, acme["auditor"], action="auth.login", actor_user_id=str(employee.user_id)
    )

    assert len(logins) == 1


async def test_a_failed_login_is_recorded_without_the_password_or_email(
    client: AsyncClient, acme: dict[str, Tenant]
) -> None:
    assert (await login(client, "emp@acme.example.com", "wrong-password-1")).status_code == 401

    (failed,) = await entries(client, acme["auditor"], action="auth.login_failed")

    assert failed["actor_user_id"] == str(acme["employee"].user_id)
    assert failed["detail"] == {"reason": "bad_password"}
    assert "wrong-password-1" not in str(failed) and "emp@acme" not in str(failed)


async def test_a_login_for_an_unknown_email_is_kept_but_shown_to_no_tenant(
    client: AsyncClient, session: AsyncSession, acme: dict[str, Tenant]
) -> None:
    await login(client, "ghost@nowhere.example.com")

    rows = (
        await session.scalars(select(AuditLog).where(AuditLog.action == "auth.login_failed"))
    ).all()
    assert [(r.org_id, r.detail) for r in rows] == [(None, {"reason": "unknown_user"})]
    assert await entries(client, acme["admin"], action="auth.login_failed") == []


async def test_refresh_reuse_and_logout_are_recorded(
    client: AsyncClient, acme: dict[str, Tenant]
) -> None:
    pair = (await login(client, "emp@acme.example.com")).json()
    rotated = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": pair["refresh_token"]}
    )
    await client.post("/api/v1/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    other = (await login(client, "emp@acme.example.com")).json()
    await client.post(
        "/api/v1/auth/logout", headers={"Authorization": f"Bearer {other['access_token']}"}
    )

    auth_events = await entries(
        client, acme["auditor"], action="auth.", actor_user_id=str(acme["employee"].user_id)
    )

    assert rotated.status_code == 200
    assert [e["action"] for e in auth_events] == [
        "auth.logout",
        "auth.login",
        "auth.refresh_token_reused",
        "auth.token_refreshed",
        "auth.login",
        "auth.login",  # the fixture's own login
    ]
    assert "refresh_token" not in str(auth_events).replace("refresh_token_reused", "")


async def test_another_organization_sees_none_of_this_log(
    client: AsyncClient, api: Api, acme: dict[str, Tenant]
) -> None:
    outsider = await api.register("Globex", "admin@globex.example.com")

    seen = await entries(client, outsider)

    assert seen
    assert all(e["actor_user_id"] == str(outsider.user_id) for e in seen)


async def test_the_log_is_newest_first_and_paginated(
    client: AsyncClient, acme: dict[str, Tenant]
) -> None:
    everything = await entries(client, acme["auditor"])

    resp = await client.get(URL, headers=acme["auditor"].headers, params={"size": "2", "page": "2"})

    assert [e["id"] for e in resp.json()["items"]] == [e["id"] for e in everything[2:4]]
    assert resp.json()["total"] == len(everything)
    stamps = [e["created_at"] for e in everything]
    assert stamps == sorted(stamps, reverse=True)
