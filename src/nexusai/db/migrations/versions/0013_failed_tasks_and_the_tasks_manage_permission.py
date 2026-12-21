"""Dead letters (failed_tasks) and the tasks:manage permission (Phase 9, P9-04).

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-21 22:58:59.682601
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literal, like 0007 and 0012: a migration must not change when the application's constants do.
# tests/unit/test_permission_matrix.py checks 0007 plus 0012 plus these against the code.
PERMISSIONS = [("tasks:manage", "List and replay background tasks that used up their retries")]
GRANTS = {"org_admin": ["tasks:manage"]}


def upgrade() -> None:
    op.create_table(
        "failed_tasks",
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("reference_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=True),
        sa.Column("error", sa.String(length=500), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("resolution", sa.String(length=20), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_by", sa.Uuid(), nullable=True),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("kind IN ('ingestion')", name=op.f("ck_failed_tasks_kind")),
        sa.CheckConstraint("status IN ('dead', 'closed')", name=op.f("ck_failed_tasks_status")),
        sa.CheckConstraint(
            "resolution IN ('replayed', 'retried', 'superseded', 'document_deleted')",
            name=op.f("ck_failed_tasks_resolution"),
        ),
        sa.CheckConstraint(
            "(status = 'dead') = (resolution IS NULL)",
            name=op.f("ck_failed_tasks_closed_has_resolution"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_failed_tasks_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_failed_tasks")),
    )
    op.create_index(op.f("ix_failed_tasks_org_id"), "failed_tasks", ["org_id"], unique=False)
    op.create_index(
        "ix_failed_tasks_org_id_status_created_at",
        "failed_tasks",
        ["org_id", "status", "created_at"],
        unique=False,
    )

    perm_ids = {name: uuid.uuid4() for name, _ in PERMISSIONS}
    op.bulk_insert(
        sa.table(
            "permissions",
            sa.column("id", sa.Uuid()),
            sa.column("name", sa.String()),
            sa.column("description", sa.String()),
        ),
        [{"id": perm_ids[name], "name": name, "description": d} for name, d in PERMISSIONS],
    )
    roles = dict(op.get_bind().execute(sa.text("SELECT name, id FROM roles")).all())
    op.bulk_insert(
        sa.table(
            "role_permissions",
            sa.column("role_id", sa.Uuid()),
            sa.column("permission_id", sa.Uuid()),
        ),
        [
            {"role_id": roles[role], "permission_id": perm_ids[perm]}
            for role, perms in GRANTS.items()
            for perm in perms
        ],
    )


def downgrade() -> None:
    names = [name for name, _ in PERMISSIONS]
    # role_permissions rows go with the permission (ON DELETE CASCADE).
    op.execute(
        sa.text("DELETE FROM permissions WHERE name IN :names").bindparams(
            sa.bindparam("names", value=names, expanding=True)
        )
    )
    op.drop_index("ix_failed_tasks_org_id_status_created_at", table_name="failed_tasks")
    op.drop_index(op.f("ix_failed_tasks_org_id"), table_name="failed_tasks")
    op.drop_table("failed_tasks")
