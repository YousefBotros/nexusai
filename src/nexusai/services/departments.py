"""Creating departments (P10-05)."""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.exceptions import ConflictError
from nexusai.db.models.organization import Department
from nexusai.db.repositories.department import DepartmentRepository
from nexusai.services.audit import audit_entry

DUPLICATE = "A department with this name already exists"


async def create_department(
    session: AsyncSession, org_id: uuid.UUID, *, name: str, actor_user_id: uuid.UUID
) -> Department:
    """Names are unique per organization (uq_departments_org_id_name). A duplicate is found by
    that constraint, at the flush or, for a concurrent insert, at the commit; either way it is a
    409, never a 500."""
    try:
        department = await DepartmentRepository(session, org_id).add(Department(name=name))
        session.add(
            audit_entry(
                org_id=org_id,
                actor_user_id=actor_user_id,
                action="department.created",
                resource_type="department",
                resource_id=department.id,
                detail={"name": name},
            )
        )
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(DUPLICATE) from exc
    await session.refresh(department)
    return department
