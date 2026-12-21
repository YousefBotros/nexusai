import logging
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.config import Settings
from nexusai.core.constants import RoleName
from nexusai.core.exceptions import AuthenticationError, BadRequestError, ConflictError
from nexusai.db.models.audit import AuditLog
from nexusai.db.models.auth import RefreshToken
from nexusai.db.models.organization import Organization
from nexusai.db.models.user import User
from nexusai.db.repositories.auth import RefreshTokenRepository
from nexusai.db.repositories.unscoped import (
    LoginLookupRepository,
    OrganizationRepository,
    RefreshTokenLookupRepository,
)
from nexusai.db.repositories.user import UserRepository
from nexusai.db.session import release_connection
from nexusai.security.jwt import (
    TokenClaims,
    create_access_token,
    hash_refresh_token,
    new_refresh_token,
)
from nexusai.security.passwords import verify_password_async
from nexusai.security.revocation import RevocationList
from nexusai.services.audit import audit_entry
from nexusai.services.users import (
    UserWithRoles,
    commit_or_conflict,
    normalize_email,
    stage_user,
)


@dataclass(frozen=True)
class RegisteredOrganization:
    organization: Organization
    admin: UserWithRoles


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class IssuedToken:
    access_token: str
    expires_in: int
    refresh_token: str
    refresh_expires_in: int


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:100].strip("-")
    if not slug:
        raise BadRequestError("Organization name must contain letters or digits")
    return slug


async def register_organization(
    session: AsyncSession,
    *,
    organization_name: str,
    email: str,
    password: str,
    full_name: str,
) -> RegisteredOrganization:
    """Self-serve tenant signup: creates an organization and its first org_admin.

    Joining an *existing* organization is intentionally not possible here;
    org admins add users (`POST /users`). Hardened further in Phase 5.
    """
    slug = slugify(organization_name)
    orgs = OrganizationRepository(session)
    if await orgs.get_by_slug(slug) is not None:
        raise ConflictError("An organization with this name already exists")
    org = await orgs.add(Organization(name=organization_name.strip(), slug=slug))
    admin = await stage_user(
        session,
        org.id,
        email=email,
        password=password,
        full_name=full_name,
        roles=[RoleName.ORG_ADMIN],
    )
    session.add(
        audit_entry(
            org_id=org.id,
            actor_user_id=admin.user.id,
            action="organization.registered",
            resource_type="organization",
            resource_id=org.id,
            detail={"admin_user_id": str(admin.user.id)},
        )
    )
    await commit_or_conflict(session, "Organization or email already exists")
    return RegisteredOrganization(organization=org, admin=admin)


async def authenticate(
    session: AsyncSession, settings: Settings, *, email: str, password: str
) -> IssuedToken:
    invalid = AuthenticationError("Incorrect email or password")
    user = await LoginLookupRepository(session).find_user_by_email(normalize_email(email))
    await release_connection(session)  # Argon2 takes a while; hold no connection through it
    # Always run a password verification (dummy hash if no user) for uniform timing.
    password_ok = await verify_password_async(user.password_hash if user else None, password)
    failure = _login_failure(user, password_ok)
    if failure is None and user is not None:
        org = await OrganizationRepository(session).get(user.org_id)
        if org is None or not org.is_active:
            failure = "inactive_organization"
    if failure is not None or user is None:
        # Committed before raising, so the failure is recorded. The email is not stored: for an
        # unknown address it is not tied to any tenant, and it may be someone's password typo.
        session.add(
            audit_entry(
                org_id=user.org_id if user else None,
                actor_user_id=user.id if user else None,
                action="auth.login_failed",
                detail={"reason": failure},
            )
        )
        await session.commit()
        raise invalid
    issued = await _issue(session, settings, user, family_id=uuid.uuid4(), now=_now())
    session.add(_auth_event(user.org_id, user.id, "auth.login"))
    await session.commit()
    return issued


def _login_failure(user: User | None, password_ok: bool) -> str | None:
    if user is None:
        return "unknown_user"
    if not password_ok:
        return "bad_password"
    if not user.is_active:
        return "inactive_user"
    return None


def _auth_event(org_id: uuid.UUID, user_id: uuid.UUID, action: str, **detail: str) -> AuditLog:
    return audit_entry(org_id=org_id, actor_user_id=user_id, action=action, detail=detail)


async def refresh(
    session: AsyncSession,
    settings: Settings,
    revocations: RevocationList,
    *,
    refresh_token: str,
    now: datetime | None = None,
) -> IssuedToken:
    """Rotate: spend `refresh_token` and issue a new pair in the same family. Presenting a token
    that was already spent or revoked is treated as theft: the whole family is revoked, along
    with the access tokens it issued, so neither the thief nor the victim keeps a session."""
    now = now or _now()
    invalid = AuthenticationError("Invalid or expired refresh token")
    row = await RefreshTokenLookupRepository(session).find_by_hash(
        hash_refresh_token(refresh_token)
    )
    if row is None:
        raise invalid
    tokens = RefreshTokenRepository(session, row.org_id)
    if _aware(row.expires_at) <= now:
        raise invalid
    if not await tokens.mark_used(row.id, now):
        session.add(
            _auth_event(
                row.org_id, row.user_id, "auth.refresh_token_reused", family_id=str(row.family_id)
            )
        )
        await _revoke_family(session, revocations, tokens, row.family_id, now)
        log.warning(
            "refresh_token_reuse",
            extra={"org_id": str(row.org_id), "family_id": str(row.family_id)},
        )
        raise invalid
    user = await LoginLookupRepository(session).get_active_user(row.user_id, row.org_id)
    if user is None:
        await _revoke_family(session, revocations, tokens, row.family_id, now)
        raise invalid
    issued = await _issue(session, settings, user, family_id=row.family_id, now=now)
    session.add(
        _auth_event(user.org_id, user.id, "auth.token_refreshed", family_id=str(row.family_id))
    )
    await session.commit()
    return issued


async def logout(
    session: AsyncSession,
    revocations: RevocationList,
    claims: TokenClaims,
    *,
    refresh_token: str | None,
    now: datetime | None = None,
) -> None:
    """End the presented access token and, if given, the caller's own refresh-token family. A
    refresh token that is unknown or someone else's is ignored, so logout reveals nothing."""
    now = now or _now()
    await revocations.revoke(claims.jti, _seconds_until(claims.expires_at, now))
    session.add(_auth_event(claims.org_id, claims.user_id, "auth.logout"))
    row = None
    if refresh_token is not None:
        row = await RefreshTokenLookupRepository(session).find_by_hash(
            hash_refresh_token(refresh_token)
        )
    if row is None or row.org_id != claims.org_id or row.user_id != claims.user_id:
        await session.commit()
        return
    tokens = RefreshTokenRepository(session, row.org_id)
    await _revoke_family(session, revocations, tokens, row.family_id, now)


async def _issue(
    session: AsyncSession, settings: Settings, user: User, *, family_id: uuid.UUID, now: datetime
) -> IssuedToken:
    roles = (await UserRepository(session, user.org_id).roles_by_user_ids([user.id])).get(
        user.id, []
    )
    access = create_access_token(
        settings, user_id=user.id, org_id=user.org_id, roles=roles, now=now
    )
    refresh_token = new_refresh_token()
    refresh_ttl = timedelta(days=settings.jwt_refresh_ttl_days)
    session.add(
        RefreshToken(
            org_id=user.org_id,
            user_id=user.id,
            family_id=family_id,
            token_hash=hash_refresh_token(refresh_token),
            access_jti=access.jti,
            access_expires_at=access.expires_at,
            expires_at=now + refresh_ttl,
        )
    )
    await session.flush()
    return IssuedToken(
        access_token=access.token,
        expires_in=access.expires_in,
        refresh_token=refresh_token,
        refresh_expires_in=int(refresh_ttl.total_seconds()),
    )


async def _revoke_family(
    session: AsyncSession,
    revocations: RevocationList,
    tokens: RefreshTokenRepository,
    family_id: uuid.UUID,
    now: datetime,
) -> None:
    # Commit before touching Redis: the family must be dead in Postgres even if Redis fails.
    family = await tokens.revoke_family(family_id, now)
    await session.commit()
    for token in family:
        await revocations.revoke(
            token.access_jti, _seconds_until(_aware(token.access_expires_at), now)
        )


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(moment: datetime) -> datetime:
    """SQLite returns naive datetimes; they are UTC."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _seconds_until(moment: datetime, now: datetime) -> int:
    return max(0, int((moment - now).total_seconds()) + 1)
