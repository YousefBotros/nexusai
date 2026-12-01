"""Tenant-scoped repository base class.

Design guarantee: a repository for a tenant-owned model cannot be built without
an `org_id`, and every query it issues is filtered by that `org_id`. There is no
code path that reads or writes another tenant's rows through this class.
"""

import uuid
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar, Generic, TypeVar

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.exceptions import BadRequestError, NotFoundError
from nexusai.core.pagination import PageParams
from nexusai.db.base import TenantModel

ModelT = TypeVar("ModelT", bound=TenantModel)


class TenantRepository(Generic[ModelT]):
    model: ClassVar[type[Any]]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        model = cls.__dict__.get("model")
        if model is not None and not (isinstance(model, type) and issubclass(model, TenantModel)):
            raise TypeError(f"{cls.__name__}.model must be a TenantModel subclass")

    def __init__(self, session: AsyncSession, org_id: uuid.UUID) -> None:
        if getattr(type(self), "model", None) is None:
            raise TypeError("TenantRepository must be subclassed with a `model`")
        if not isinstance(org_id, uuid.UUID):
            raise TypeError("org_id (uuid.UUID) is required for a tenant-scoped repository")
        self._session = session
        self.org_id = org_id

    # -- query helpers -------------------------------------------------
    def _select(self) -> Select[Any]:  # row typing differs across SQLAlchemy 2.x minors
        return select(self.model).where(self.model.org_id == self.org_id)

    def _column(self, name: str) -> Any:
        if name not in self.model.__table__.columns:
            raise BadRequestError(f"Unknown field: {name}")
        return getattr(self.model, name)

    # -- reads ---------------------------------------------------------
    async def get(self, entity_id: uuid.UUID) -> ModelT | None:
        result = await self._session.scalars(self._select().where(self.model.id == entity_id))
        return result.one_or_none()

    async def require(self, entity_id: uuid.UUID) -> ModelT:
        entity = await self.get(entity_id)
        if entity is None:
            raise NotFoundError(f"{self.model.__name__} not found")
        return entity

    async def list_page(
        self,
        params: PageParams,
        *,
        filters: Mapping[str, Any] | None = None,
        order_by: str = "created_at",
        descending: bool = False,
    ) -> tuple[Sequence[ModelT], int]:
        stmt = self._select()
        count_stmt = (
            select(func.count()).select_from(self.model).where(self.model.org_id == self.org_id)
        )
        for key, value in (filters or {}).items():
            column = self._column(key)
            stmt = stmt.where(column == value)
            count_stmt = count_stmt.where(column == value)
        order_col = self._column(order_by)
        stmt = stmt.order_by(order_col.desc() if descending else order_col.asc(), self.model.id)
        stmt = stmt.limit(params.size).offset(params.offset)
        rows = (await self._session.scalars(stmt)).all()
        total = (await self._session.execute(count_stmt)).scalar_one()
        return rows, total

    # -- writes --------------------------------------------------------
    async def add(self, entity: ModelT) -> ModelT:
        if entity.org_id is None:
            entity.org_id = self.org_id
        elif entity.org_id != self.org_id:
            raise ValueError("Entity org_id does not match the repository's org_id")
        self._session.add(entity)
        await self._session.flush()
        return entity

    async def delete(self, entity: ModelT) -> None:
        if entity.org_id != self.org_id:
            raise ValueError("Entity org_id does not match the repository's org_id")
        await self._session.delete(entity)
        await self._session.flush()
