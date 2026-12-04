"""Duplicate protection for in-flight and ready versions (Phase 2, Task 5).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-04 09:00:00

Adds one partial unique index: within an organization, at most one version in state
QUEUED, PROCESSING or READY may carry a given content hash. The existing index covers only
current versions, which left a window where two concurrent uploads of identical content
could both be accepted. FAILED and RETIRED versions are excluded, so a retry or a rollback to
earlier content still works.

Upgrade refuses to run if such duplicates already exist, so the index never fails silently.
Downgrade drops only this index.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "uq_document_versions_active_content"
PREDICATE = "ingestion_status IN ('QUEUED', 'PROCESSING', 'READY')"


def upgrade() -> None:
    bind = op.get_bind()
    duplicates = bind.execute(
        sa.text(
            "SELECT org_id, content_sha256, count(*) FROM document_versions "
            f"WHERE {PREDICATE} GROUP BY org_id, content_sha256 HAVING count(*) > 1"
        )
    ).all()
    if duplicates:
        raise RuntimeError(
            f"Refusing to create {INDEX}: {len(duplicates)} duplicate active content group(s)."
        )
    op.create_index(
        INDEX,
        "document_versions",
        ["org_id", "content_sha256"],
        unique=True,
        postgresql_where=sa.text(PREDICATE),
        sqlite_where=sa.text(PREDICATE),
    )


def downgrade() -> None:
    op.drop_index(INDEX, table_name="document_versions")
