from typing import Annotated

from fastapi import APIRouter, Depends

from nexusai.api.deps import SessionDep, require
from nexusai.api.schemas.common import UserCreate, UserOut
from nexusai.core.constants import Permission
from nexusai.core.pagination import Page, PageParams, page_params
from nexusai.security.principal import Principal
from nexusai.services import users as user_service

router = APIRouter(prefix="/users", tags=["users"])

UserReader = Annotated[Principal, Depends(require(Permission.USERS_READ))]
UserManager = Annotated[Principal, Depends(require(Permission.USERS_MANAGE))]


@router.get("", response_model=Page[UserOut])
async def list_users(
    principal: UserReader,
    session: SessionDep,
    params: Annotated[PageParams, Depends(page_params)],
) -> Page[UserOut]:
    """List users in the caller's organization (never any other)."""
    items, total = await user_service.list_users(session, principal.org_id, params)
    return Page.build([UserOut.from_service(i) for i in items], total, params)


@router.post("", response_model=UserOut, status_code=201)
async def create_user(body: UserCreate, principal: UserManager, session: SessionDep) -> UserOut:
    created = await user_service.create_user(
        session,
        principal.org_id,
        email=body.email,
        password=body.password,
        full_name=body.full_name,
        roles=body.roles,
        department_id=body.department_id,
        actor_user_id=principal.user_id,
    )
    return UserOut.from_service(created)
