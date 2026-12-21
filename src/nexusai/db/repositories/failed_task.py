"""Dead letters of one organization (P9-04)."""

from __future__ import annotations

from nexusai.db.models.failed_task import FailedTask
from nexusai.db.repositories.base import TenantRepository


class FailedTaskRepository(TenantRepository[FailedTask]):
    model = FailedTask
