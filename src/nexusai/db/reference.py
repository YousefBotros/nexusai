"""Idempotent reference data: roles (migration 0002) and the permission matrix (migration 0007).
Used where the schema is built from metadata instead of migrations, i.e. tests."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.constants import PERMISSION_DESCRIPTIONS, ROLE_DESCRIPTIONS, ROLE_PERMISSIONS
from nexusai.db.models.user import Permission, Role, RolePermission


async def ensure_roles(session: AsyncSession) -> None:
    existing = set((await session.execute(select(Role.name))).scalars().all())
    for name, description in ROLE_DESCRIPTIONS.items():
        if name.value not in existing:
            session.add(Role(name=name.value, description=description))
    await session.flush()
    await _ensure_permissions(session)
    await session.commit()


async def _ensure_permissions(session: AsyncSession) -> None:
    existing = set((await session.execute(select(Permission.name))).scalars().all())
    for perm, description in PERMISSION_DESCRIPTIONS.items():
        if perm.value not in existing:
            session.add(Permission(name=perm.value, description=description))
    await session.flush()
    role_ids = dict((await session.execute(select(Role.name, Role.id))).all())
    perm_ids = dict((await session.execute(select(Permission.name, Permission.id))).all())
    rows = await session.execute(select(RolePermission.role_id, RolePermission.permission_id))
    pairs = {(role_id, perm_id) for role_id, perm_id in rows.all()}
    for role, perms in ROLE_PERMISSIONS.items():
        for perm in perms:
            pair = (role_ids[role.value], perm_ids[perm.value])
            if pair not in pairs:
                session.add(RolePermission(role_id=pair[0], permission_id=pair[1]))
