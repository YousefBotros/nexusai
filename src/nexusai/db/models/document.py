import uuid

from sqlalchemy import BigInteger, ForeignKeyConstraint, Index, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from nexusai.db.base import TenantModel


class Document(TenantModel):
    """Document metadata. Ingestion state/versions are expanded in Phase 2."""

    __tablename__ = "documents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "department_id"],
            ["departments.org_id", "departments.id"],
            name="fk_documents_org_department",
        ),
        ForeignKeyConstraint(
            ["org_id", "uploaded_by"],
            ["users.org_id", "users.id"],
            name="fk_documents_org_uploader",
        ),
        Index("ix_documents_org_id_sha256", "org_id", "sha256"),
    )

    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    filename: Mapped[str] = mapped_column(String(300), nullable=False)
    content_type: Mapped[str] = mapped_column(String(150), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="uploaded", nullable=False)
    current_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
