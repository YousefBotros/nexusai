import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, MetaData, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

# Portable JSON; JSONB on Postgres.
JSONType = JSON().with_variant(JSONB(), "postgresql")


def check_in(column: str, enum_cls: type[StrEnum]) -> str:
    """SQL `col IN ('A', 'B')` built from an enum, so DB CHECKs follow the code enums."""
    values = ", ".join(f"'{member.value}'" for member in enum_cls)
    return f"{column} IN ({values})"


def partial(where_sql: str) -> dict[str, Any]:
    """Partial-index predicate for Postgres (enforced) and SQLite (used in tests)."""
    return {"postgresql_where": text(where_sql), "sqlite_where": text(where_sql)}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UUIDPkMixin:
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class TenantModel(UUIDPkMixin, TimestampMixin, Base):
    """Base for every tenant-owned table: it always carries a NOT NULL `org_id`.

    `TenantRepository` only accepts subclasses of this, so a tenant table without
    `org_id` cannot be wrapped in a repository.
    """

    __abstract__ = True

    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
