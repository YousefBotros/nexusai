from nexusai.db.models.organization import Department
from nexusai.db.repositories.base import TenantRepository


class DepartmentRepository(TenantRepository[Department]):
    model = Department
