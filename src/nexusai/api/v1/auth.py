from typing import Annotated

from fastapi import APIRouter, Depends, Response
from fastapi.security import OAuth2PasswordRequestForm

from nexusai.api.deps import ClaimsDep, PrincipalDep, RevocationsDep, SessionDep, SettingsDep
from nexusai.api.schemas.common import (
    LogoutRequest,
    OrganizationOut,
    RefreshRequest,
    RegisterRequest,
    RegisterResponse,
    TokenResponse,
    UserOut,
)
from nexusai.core.exceptions import AuthenticationError, PermissionDeniedError
from nexusai.db.repositories.user import UserRepository
from nexusai.services import auth as auth_service
from nexusai.services.users import UserWithRoles

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=RegisterResponse, status_code=201)
async def register(
    body: RegisterRequest, session: SessionDep, settings: SettingsDep
) -> RegisterResponse:
    """Create a new organization and its first `org_admin` user."""
    if not settings.registration_enabled:
        raise PermissionDeniedError("Self-service registration is turned off")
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
    """OAuth2 password flow: `username` is the user's email. Starts a new refresh-token family."""
    issued = await auth_service.authenticate(
        session, settings, email=form.username, password=form.password
    )
    return _token_response(issued)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    body: RefreshRequest,
    session: SessionDep,
    settings: SettingsDep,
    revocations: RevocationsDep,
) -> TokenResponse:
    """Exchange a refresh token for a new pair. Each refresh token works once; presenting a spent
    one ends every session of its family."""
    issued = await auth_service.refresh(
        session, settings, revocations, refresh_token=body.refresh_token
    )
    return _token_response(issued)


@router.post("/logout", status_code=204, response_class=Response)
async def logout(
    claims: ClaimsDep,
    session: SessionDep,
    revocations: RevocationsDep,
    body: LogoutRequest | None = None,
) -> Response:
    """Revoke the presented access token and, if given, the refresh token's family."""
    await auth_service.logout(
        session, revocations, claims, refresh_token=body.refresh_token if body else None
    )
    return Response(status_code=204)


def _token_response(issued: auth_service.IssuedToken) -> TokenResponse:
    return TokenResponse(
        access_token=issued.access_token,
        expires_in=issued.expires_in,
        refresh_token=issued.refresh_token,
        refresh_expires_in=issued.refresh_expires_in,
    )


@router.get("/me", response_model=UserOut)
async def me(principal: PrincipalDep, session: SessionDep) -> UserOut:
    user = await UserRepository(session, principal.org_id).get(principal.user_id)
    if user is None:  # deleted between auth check and read
        raise AuthenticationError()
    return UserOut.from_service(UserWithRoles(user=user, roles=sorted(principal.roles)))
