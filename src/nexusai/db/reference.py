"""Idempotent reference data (roles). Mirrors the roles seeded by migration 0002."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.constants import ROLE_DESCRIPTIONS
from nexusai.db.models.user import Role


async def ensure_roles(session: AsyncSession) -> None:
    existing = set((await session.execute(select(Role.name))).scalars().all())
    for name, description in ROLE_DESCRIPTIONS.items():
        if name.value not in existing:
            session.add(Role(name=name.value, description=description))
    await session.commit()
