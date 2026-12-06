"""Database-controlled retry eligibility for ingestion jobs (Phase 2, Task 12).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-05 10:00:00

Adds `ingestion_jobs.next_retry_at` and an index for dispatcher queries. Until now Celery's
own autoretry and the database both scheduled retries; the database is now the only scheduler.
Downgrade refuses to run while any job is waiting for a retry, so no scheduled work is lost.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ingestion_jobs",
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_ingestion_jobs_status_next_retry",
        "ingestion_jobs",
        ["status", "next_retry_at"],
        unique=False,
    )


def downgrade() -> None:
    bind = op.get_bind()
    waiting = bind.execute(
        sa.text(
            "SELECT count(*) FROM ingestion_jobs "
            "WHERE status = 'QUEUED' AND next_retry_at IS NOT NULL"
        )
    ).scalar_one()
    if waiting:
        raise RuntimeError(
            f"Refusing to downgrade: {waiting} job(s) are waiting for a scheduled retry."
        )
    op.drop_index("ix_ingestion_jobs_status_next_retry", table_name="ingestion_jobs")
    op.drop_column("ingestion_jobs", "next_retry_at")
