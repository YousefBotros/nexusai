from sqlalchemy import Boolean, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from nexusai.db.base import Base, TenantModel, TimestampMixin, UUIDPkMixin


class Organization(UUIDPkMixin, TimestampMixin, Base):
    """The tenant itself. Not tenant-scoped (it *is* the scope)."""

    __tablename__ = "organizations"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class Department(TenantModel):
    __tablename__ = "departments"
    __table_args__ = (
        # Target of composite FKs so other tables can only reference same-org departments.
        UniqueConstraint("org_id", "id", name="uq_departments_org_id_id"),
        UniqueConstraint("org_id", "name", name="uq_departments_org_id_name"),
    )

    name: Mapped[str] = mapped_column(String(100), nullable=False)
