import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.constants import RoleName
from nexusai.core.exceptions import AppError, ConflictError, NotFoundError
from nexusai.core.pagination import PageParams
from nexusai.db.models.user import User
from nexusai.db.repositories.department import DepartmentRepository
from nexusai.db.repositories.unscoped import LoginLookupRepository, RoleRepository
from nexusai.db.repositories.user import UserRepository
from nexusai.security.passwords import hash_password_async


@dataclass(frozen=True)
class UserWithRoles:
    user: User
    roles: list[str]


def normalize_email(email: str) -> str:
    return email.strip().lower()


async def stage_user(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    email: str,
    password: str,
    full_name: str,
    roles: Sequence[RoleName],
    department_id: uuid.UUID | None = None,
) -> UserWithRoles:
    """Add a user + roles to the session without committing (caller owns the transaction)."""
    email = normalize_email(email)
    if (
        department_id is not None
        and await DepartmentRepository(session, org_id).get(department_id) is None
    ):
        raise NotFoundError("Department not found")
    if await LoginLookupRepository(session).find_user_by_email(email) is not None:
        raise ConflictError("A user with this email already exists")

    role_rows = await RoleRepository(session).get_by_names([r.value for r in roles])
    if len(role_rows) != len(set(roles)):
        raise AppError("Roles are not provisioned; run migrations")

    repo = UserRepository(session, org_id)
    user = await repo.add(
        User(
            org_id=org_id,
            email=email,
            full_name=full_name.strip(),
            password_hash=await hash_password_async(password),
            department_id=department_id,
        )
    )
    await repo.set_roles(user, role_rows)
    return UserWithRoles(user=user, roles=sorted(r.name for r in role_rows))


async def commit_or_conflict(session: AsyncSession, message: str) -> None:
    try:
        await session.commit()
    except IntegrityError as exc:  # e.g. concurrent duplicate email / slug
        await session.rollback()
        raise ConflictError(message) from exc


async def create_user(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    email: str,
    password: str,
    full_name: str,
    roles: Sequence[RoleName],
    department_id: uuid.UUID | None = None,
) -> UserWithRoles:
    created = await stage_user(
        session,
        org_id,
        email=email,
        password=password,
        full_name=full_name,
        roles=roles,
        department_id=department_id,
    )
    await commit_or_conflict(session, "A user with this email already exists")
    return created


async def list_users(
    session: AsyncSession, org_id: uuid.UUID, params: PageParams
) -> tuple[list[UserWithRoles], int]:
    repo = UserRepository(session, org_id)
    users, total = await repo.list_page(params, order_by="created_at")
    roles = await repo.roles_by_user_ids([u.id for u in users])
    return [UserWithRoles(user=u, roles=roles.get(u.id, [])) for u in users], total
