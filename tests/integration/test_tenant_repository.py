"""Proves the Phase 1 exit criterion: a repository query without org_id is
impossible by design, and a repository can never see or touch another tenant."""

import uuid

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.exceptions import NotFoundError
from nexusai.core.pagination import PageParams
from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.user import User
from nexusai.db.repositories.base import TenantRepository
from nexusai.db.repositories.department import DepartmentRepository
from nexusai.db.repositories.user import UserRepository


async def _two_orgs(session: AsyncSession) -> tuple[Organization, Organization]:
    a, b = Organization(name="A", slug="a"), Organization(name="B", slug="b")
    session.add_all([a, b])
    await session.flush()
    return a, b


# ---- construction: no org_id => no repository -------------------------------
def test_cannot_construct_without_org_id(session: AsyncSession) -> None:
    with pytest.raises(TypeError):
        DepartmentRepository(session)  # type: ignore[call-arg]


@pytest.mark.parametrize("bad", [None, "not-a-uuid", 123])
def test_cannot_construct_with_invalid_org_id(session: AsyncSession, bad: object) -> None:
    with pytest.raises(TypeError):
        DepartmentRepository(session, bad)  # type: ignore[arg-type]


def test_base_class_cannot_be_used_directly(session: AsyncSession) -> None:
    with pytest.raises(TypeError):
        TenantRepository(session, uuid.uuid4())


def test_repository_requires_a_tenant_model() -> None:
    with pytest.raises(TypeError):

        class Bad(TenantRepository[Department]):  # noqa: F841
            model = Organization  # not a TenantModel


# ---- isolation ----------------------------------------------------------------
async def test_get_never_returns_another_tenants_row(session: AsyncSession) -> None:
    a, b = await _two_orgs(session)
    dept_b = await DepartmentRepository(session, b.id).add(Department(name="HR"))

    assert await DepartmentRepository(session, b.id).get(dept_b.id) is not None
    assert await DepartmentRepository(session, a.id).get(dept_b.id) is None
    with pytest.raises(NotFoundError):
        await DepartmentRepository(session, a.id).require(dept_b.id)


async def test_list_and_count_are_scoped(session: AsyncSession) -> None:
    a, b = await _two_orgs(session)
    repo_a, repo_b = DepartmentRepository(session, a.id), DepartmentRepository(session, b.id)
    for name in ("HR", "IT", "Finance"):
        await repo_a.add(Department(name=name))
    await repo_b.add(Department(name="HR"))

    rows_a, total_a = await repo_a.list_page(PageParams(page=1, size=10))
    rows_b, total_b = await repo_b.list_page(PageParams(page=1, size=10))
    assert total_a == 3 and {r.org_id for r in rows_a} == {a.id}
    assert total_b == 1 and {r.org_id for r in rows_b} == {b.id}


async def test_pagination_and_filters(session: AsyncSession) -> None:
    a, _ = await _two_orgs(session)
    repo = DepartmentRepository(session, a.id)
    for i in range(5):
        await repo.add(Department(name=f"D{i}"))
    page2, total = await repo.list_page(PageParams(page=2, size=2), order_by="name")
    assert total == 5 and [d.name for d in page2] == ["D2", "D3"]
    filtered, total = await repo.list_page(PageParams(), filters={"name": "D4"})
    assert total == 1 and filtered[0].name == "D4"


async def test_filter_on_unknown_column_is_rejected(session: AsyncSession) -> None:
    a, _ = await _two_orgs(session)
    from nexusai.core.exceptions import BadRequestError

    with pytest.raises(BadRequestError):
        await DepartmentRepository(session, a.id).list_page(
            PageParams(), filters={"nonexistent; drop table users": 1}
        )


async def test_add_fills_org_id_and_rejects_mismatch(session: AsyncSession) -> None:
    a, b = await _two_orgs(session)
    repo_a = DepartmentRepository(session, a.id)
    d = await repo_a.add(Department(name="Ops"))
    assert d.org_id == a.id
    with pytest.raises(ValueError):
        await repo_a.add(Department(name="Sneaky", org_id=b.id))


async def test_delete_rejects_foreign_entity(session: AsyncSession) -> None:
    a, b = await _two_orgs(session)
    foreign = await DepartmentRepository(session, b.id).add(Department(name="X"))
    with pytest.raises(ValueError):
        await DepartmentRepository(session, a.id).delete(foreign)


async def test_user_repo_email_lookup_is_scoped(session: AsyncSession) -> None:
    a, b = await _two_orgs(session)
    await UserRepository(session, b.id).add(User(email="x@b.com", full_name="X", password_hash="h"))
    assert await UserRepository(session, a.id).get_by_email("x@b.com") is None
    assert await UserRepository(session, b.id).get_by_email("x@b.com") is not None


# ---- database-level same-tenant references ------------------------------------
async def test_db_rejects_cross_tenant_department_reference(session: AsyncSession) -> None:
    a, b = await _two_orgs(session)
    dept_b = await DepartmentRepository(session, b.id).add(Department(name="HR"))
    with pytest.raises(IntegrityError):
        await UserRepository(session, a.id).add(
            User(email="u@a.com", full_name="U", password_hash="h", department_id=dept_b.id)
        )
