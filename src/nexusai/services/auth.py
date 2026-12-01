import re
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.config import Settings
from nexusai.core.constants import RoleName
from nexusai.core.exceptions import AuthenticationError, BadRequestError, ConflictError
from nexusai.db.models.organization import Organization
from nexusai.db.repositories.unscoped import (
    LoginLookupRepository,
    OrganizationRepository,
)
from nexusai.db.repositories.user import UserRepository
from nexusai.security.jwt import create_access_token
from nexusai.security.passwords import verify_password_async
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


@dataclass(frozen=True)
class IssuedToken:
    access_token: str
    expires_in: int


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
    await commit_or_conflict(session, "Organization or email already exists")
    return RegisteredOrganization(organization=org, admin=admin)


async def authenticate(
    session: AsyncSession, settings: Settings, *, email: str, password: str
) -> IssuedToken:
    invalid = AuthenticationError("Incorrect email or password")
    user = await LoginLookupRepository(session).find_user_by_email(normalize_email(email))
    # Always run a password verification (dummy hash if no user) for uniform timing.
    password_ok = await verify_password_async(user.password_hash if user else None, password)
    if user is None or not password_ok or not user.is_active:
        raise invalid
    org = await OrganizationRepository(session).get(user.org_id)
    if org is None or not org.is_active:
        raise invalid
    roles = (await UserRepository(session, user.org_id).roles_by_user_ids([user.id])).get(
        user.id, []
    )
    token, expires_in = create_access_token(
        settings, user_id=user.id, org_id=user.org_id, roles=roles
    )
    return IssuedToken(access_token=token, expires_in=expires_in)
