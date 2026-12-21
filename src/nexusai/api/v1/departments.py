"""Departments of the caller's organization (P6-06: the UI's upload form needs to name one).

Names and ids only; any member may list them, like the org chart they mirror.
"""

import uuid

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

from nexusai.api.deps import PrincipalDep, SessionDep
from nexusai.db.repositories.department import DepartmentRepository

router = APIRouter(prefix="/departments", tags=["departments"])


class DepartmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


@router.get("", response_model=list[DepartmentOut], summary="List your organization's departments")
async def list_departments(principal: PrincipalDep, session: SessionDep) -> list[DepartmentOut]:
    rows = await DepartmentRepository(session, principal.org_id).all_by_name()
    return [DepartmentOut.model_validate(r) for r in rows]
