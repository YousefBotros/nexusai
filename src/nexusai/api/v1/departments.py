"""Departments of the caller's organization.

Any member may list them (P6-06: the UI's upload form names one), like the org chart they
mirror. Org admins create them (P10-05): a deployed environment runs with APP_ENV=prod, where
demo seeding is refused, and every upload names a department, so without this a newly
registered organization could never upload.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from nexusai.api.deps import PrincipalDep, SessionDep, require
from nexusai.core.constants import Permission
from nexusai.db.repositories.department import DepartmentRepository
from nexusai.security.principal import Principal
from nexusai.services import departments as department_service

router = APIRouter(prefix="/departments", tags=["departments"])

# Departments are where users are placed; the permission that places users (org admins only,
# ROLE_PERMISSIONS) also shapes the structure they are placed in.
OrgStructureManager = Annotated[Principal, Depends(require(Permission.USERS_MANAGE))]

DepartmentName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class DepartmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class DepartmentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")  # never an org id: it comes from the token

    name: DepartmentName = Field(max_length=100)


@router.get("", response_model=list[DepartmentOut], summary="List your organization's departments")
async def list_departments(principal: PrincipalDep, session: SessionDep) -> list[DepartmentOut]:
    rows = await DepartmentRepository(session, principal.org_id).all_by_name()
    return [DepartmentOut.model_validate(r) for r in rows]


@router.post(
    "",
    response_model=DepartmentOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create a department in your organization",
)
async def create_department(
    body: DepartmentCreate, principal: OrgStructureManager, session: SessionDep
) -> DepartmentOut:
    department = await department_service.create_department(
        session, principal.org_id, name=body.name, actor_user_id=principal.user_id
    )
    return DepartmentOut.model_validate(department)
