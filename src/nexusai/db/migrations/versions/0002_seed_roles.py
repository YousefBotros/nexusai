"""seed roles

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-01 12:30:00
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literal copy on purpose: migrations must not change when application code does.
ROLES = [
    ("employee", "Regular employee"),
    ("manager", "Team manager; can approve workflow requests"),
    ("dept_admin", "Department administrator"),
    ("org_admin", "Organization administrator"),
    ("auditor", "Read-only access to audit data"),
]


def upgrade() -> None:
    roles = sa.table(
        "roles",
        sa.column("id", sa.Uuid()),
        sa.column("name", sa.String()),
        sa.column("description", sa.String()),
    )
    op.bulk_insert(
        roles,
        [{"id": uuid.uuid4(), "name": name, "description": desc} for name, desc in ROLES],
    )


def downgrade() -> None:
    names = ", ".join(f"'{name}'" for name, _ in ROLES)
    op.execute(f"DELETE FROM roles WHERE name IN ({names})")
