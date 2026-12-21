from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.config import Settings
from nexusai.core.constants import API_V1_PREFIX, Permission
from nexusai.core.exceptions import AuthenticationError, PermissionDeniedError
from nexusai.db.repositories.unscoped import LoginLookupRepository
from nexusai.db.repositories.user import UserRepository
from nexusai.security.jwt import decode_access_token
from nexusai.security.principal import Principal

# auto_error=False so we raise our own consistently-shaped 401.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{API_V1_PREFIX}/auth/token", auto_error=False)


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """One session per request. Services own commit; an unhandled error rolls back on close."""
    async with request.app.state.session_factory() as session:
        yield session


SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def get_current_principal(
    token: Annotated[str | None, Depends(oauth2_scheme)],
    session: SessionDep,
    settings: SettingsDep,
) -> Principal:
    if not token:
        raise AuthenticationError()
    claims = decode_access_token(settings, token)
    # The token must still map to an active user in the org it claims.
    user = await LoginLookupRepository(session).get_active_user(claims.user_id, claims.org_id)
    if user is None:
        raise AuthenticationError("Invalid or expired token")
    # Roles come from PostgreSQL on every request (D2), not from the token: a revoked role stops
    # working at once instead of when the token expires. The token's roles claim is informational.
    users = UserRepository(session, user.org_id)
    roles = (await users.roles_by_user_ids([user.id])).get(user.id, [])
    return Principal(
        user_id=user.id,
        org_id=user.org_id,
        email=user.email,
        roles=frozenset(roles),
        permissions=await users.permissions_of(user.id),
    )


PrincipalDep = Annotated[Principal, Depends(get_current_principal)]


def require(permission: Permission) -> Callable[..., Coroutine[Any, Any, Principal]]:
    """Route dependency: the caller's roles must grant `permission` (P5-02), else 403."""

    async def dependency(principal: PrincipalDep) -> Principal:
        if not principal.can(permission.value):
            raise PermissionDeniedError()
        return principal

    return dependency
