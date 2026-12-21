import uuid
from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import select

from nexusai.db.models.user import Permission, Role, RolePermission, User, UserRole
from nexusai.db.repositories.base import TenantRepository


class UserRepository(TenantRepository[User]):
    model = User

    async def get_by_email(self, email: str) -> User | None:
        result = await self._session.scalars(self._select().where(User.email == email))
        return result.one_or_none()

    async def set_roles(self, user: User, roles: Sequence[Role]) -> None:
        for role in roles:
            self._session.add(UserRole(org_id=self.org_id, user_id=user.id, role_id=role.id))
        await self._session.flush()

    async def roles_by_user_ids(self, user_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, list[str]]:
        if not user_ids:
            return {}
        stmt = (
            select(UserRole.user_id, Role.name)
            .join(Role, Role.id == UserRole.role_id)
            .where(UserRole.org_id == self.org_id, UserRole.user_id.in_(user_ids))
            .order_by(Role.name)
        )
        out: dict[uuid.UUID, list[str]] = defaultdict(list)
        for user_id, role_name in (await self._session.execute(stmt)).all():
            out[user_id].append(role_name)
        return out

    async def permissions_of(self, user_id: uuid.UUID) -> frozenset[str]:
        """Every permission any of the user's roles grants in this organization."""
        stmt = (
            select(Permission.name)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .join(UserRole, UserRole.role_id == RolePermission.role_id)
            .where(UserRole.org_id == self.org_id, UserRole.user_id == user_id)
            .distinct()
        )
        return frozenset((await self._session.scalars(stmt)).all())
