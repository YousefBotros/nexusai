from collections.abc import Sequence

from nexusai.db.models.organization import Department
from nexusai.db.repositories.base import TenantRepository


class DepartmentRepository(TenantRepository[Department]):
    model = Department

    async def all_by_name(self) -> Sequence[Department]:
        stmt = self._select().order_by(Department.name, Department.id)
        return (await self._session.scalars(stmt)).all()
