import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.api.rate_limit import route_class
from nexusai.core.config import Settings
from nexusai.core.constants import API_V1_PREFIX, Permission
from nexusai.core.exceptions import (
    AuthenticationError,
    PermissionDeniedError,
    ServiceUnavailableError,
)
from nexusai.core.logging import bind_log_context
from nexusai.db.models.security import SecurityEventType, Severity
from nexusai.db.repositories.unscoped import LoginLookupRepository
from nexusai.db.repositories.user import UserRepository
from nexusai.db.session import release_connection
from nexusai.security.jwt import TokenClaims, decode_access_token
from nexusai.security.principal import Principal
from nexusai.security.revocation import RevocationList
from nexusai.security.route_policy import FAILS_CLOSED
from nexusai.services.security_events import record_security_event

# auto_error=False so we raise our own consistently-shaped 401.
log = logging.getLogger(__name__)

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


def get_revocations(request: Request) -> RevocationList:
    revocations: RevocationList = request.app.state.revocations
    return revocations


RevocationsDep = Annotated[RevocationList, Depends(get_revocations)]


async def get_token_claims(
    request: Request,
    token: Annotated[str | None, Depends(oauth2_scheme)],
    settings: SettingsDep,
    revocations: RevocationsDep,
) -> TokenClaims:
    """A valid, unexpired access token that has not been revoked (logout, refresh reuse).

    If the revocation list cannot answer, the D9 split applies (ADR-0021): reads and chat go on,
    trusting the token's own short expiry; uploads, workflow submission and other writes fail."""
    if not token:
        raise AuthenticationError()
    claims = decode_access_token(settings, token)
    try:
        revoked = await revocations.is_revoked(claims.jti)
    except ServiceUnavailableError:
        cls = route_class(request)
        if cls in FAILS_CLOSED:
            raise
        log.warning("revocation_check_skipped", extra={"route_class": cls.value})
        await record_security_event(
            request.app.state.session_factory,
            event_type=SecurityEventType.STORE_UNAVAILABLE,
            severity=Severity.MEDIUM,
            source="revocation",
            org_id=claims.org_id,
            user_id=claims.user_id,
            detail={"route_class": cls.value, "policy": "fail_open"},
        )
        revoked = False
    if revoked:
        raise AuthenticationError("Invalid or expired token")
    return claims


ClaimsDep = Annotated[TokenClaims, Depends(get_token_claims)]


async def get_current_principal(claims: ClaimsDep, session: SessionDep) -> Principal:
    # The token must still map to an active user in the org it claims.
    user = await LoginLookupRepository(session).get_active_user(claims.user_id, claims.org_id)
    if user is None:
        raise AuthenticationError("Invalid or expired token")
    # Roles come from PostgreSQL on every request (D2), not from the token: a revoked role stops
    # working at once instead of when the token expires. The token's roles claim is informational.
    users = UserRepository(session, user.org_id)
    roles = (await users.roles_by_user_ids([user.id])).get(user.id, [])
    principal = Principal(
        user_id=user.id,
        org_id=user.org_id,
        email=user.email,
        roles=frozenset(roles),
        permissions=await users.permissions_of(user.id),
    )
    bind_log_context(org_id=user.org_id, user_id=user.id)
    # Identity is read; do not hold a pooled connection through the rest of the request.
    await release_connection(session)
    return principal


PrincipalDep = Annotated[Principal, Depends(get_current_principal)]


def require(permission: Permission) -> Callable[..., Coroutine[Any, Any, Principal]]:
    """Route dependency: the caller's roles must grant `permission` (P5-02), else 403."""

    async def dependency(principal: PrincipalDep) -> Principal:
        if not principal.can(permission.value):
            raise PermissionDeniedError()
        return principal

    return dependency
