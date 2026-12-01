from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.security import OAuth2PasswordRequestForm

from nexusai.api.deps import PrincipalDep, SessionDep, SettingsDep
from nexusai.api.schemas.common import (
    OrganizationOut,
    RegisterRequest,
    RegisterResponse,
    TokenResponse,
    UserOut,
)
from nexusai.core.exceptions import AuthenticationError
from nexusai.db.repositories.user import UserRepository
from nexusai.services import auth as auth_service
from nexusai.services.users import UserWithRoles

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=RegisterResponse, status_code=201)
async def register(body: RegisterRequest, session: SessionDep) -> RegisterResponse:
    """Create a new organization and its first `org_admin` user."""
    result = await auth_service.register_organization(
        session,
        organization_name=body.organization_name,
        email=body.email,
        password=body.password,
        full_name=body.full_name,
    )
    return RegisterResponse(
        organization=OrganizationOut.model_validate(result.organization),
        user=UserOut.from_service(result.admin),
    )


@router.post("/token", response_model=TokenResponse)
async def token(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    session: SessionDep,
    settings: SettingsDep,
) -> TokenResponse:
    """OAuth2 password flow: `username` is the user's email."""
    issued = await auth_service.authenticate(
        session, settings, email=form.username, password=form.password
    )
    return TokenResponse(access_token=issued.access_token, expires_in=issued.expires_in)


@router.get("/me", response_model=UserOut)
async def me(principal: PrincipalDep, session: SessionDep) -> UserOut:
    user = await UserRepository(session, principal.org_id).get(principal.user_id)
    if user is None:  # deleted between auth check and read
        raise AuthenticationError()
    return UserOut.from_service(UserWithRoles(user=user, roles=sorted(principal.roles)))
