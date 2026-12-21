"""Permission matrix (Phase 5, P5-02).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-21 04:55:05

Adds global `permissions` and `role_permissions` and seeds the matrix from the master plan's
Appendix A, plus `documents:classify` and `users:read`, which keep existing rules (AMD-033).
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# Literal copy on purpose: migrations must not change when application code does.
# tests/unit/test_permission_matrix.py checks it equals nexusai.core.constants.ROLE_PERMISSIONS.
PERMISSIONS = [
    ("documents:read", "Read document content the access rules allow (answers, search)"),
    ("documents:write", "Upload documents and versions; list and read document metadata"),
    ("documents:classify", "Change a document's access level and lifecycle"),
    ("chat:use", "Ask questions and keep conversations"),
    ("workflow:start", "Start agent runs and workflows"),
    ("workflow:approve", "Approve or reject paused workflow steps"),
    ("users:read", "List users of the organization"),
    ("users:manage", "Create users and assign roles"),
    ("audit:read", "Read the audit log and security events"),
    ("eval:run", "Run evaluations"),
]
_MEMBER = ["documents:read", "chat:use", "workflow:start"]
MATRIX = {
    "employee": _MEMBER,
    "manager": [*_MEMBER, "workflow:approve"],
    "dept_admin": [*_MEMBER, "workflow:approve", "documents:write"],
    "org_admin": [name for name, _ in PERMISSIONS],
    "auditor": ["documents:read", "users:read", "audit:read"],
}


def upgrade() -> None:
    op.create_table(
        "permissions",
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=255), nullable=False),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_permissions")),
        sa.UniqueConstraint("name", name=op.f("uq_permissions_name")),
    )
    op.create_table(
        "role_permissions",
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("permission_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["permission_id"],
            ["permissions.id"],
            name=op.f("fk_role_permissions_permission_id_permissions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["roles.id"],
            name=op.f("fk_role_permissions_role_id_roles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("role_id", "permission_id", name=op.f("pk_role_permissions")),
    )
    perm_ids = {name: uuid.uuid4() for name, _ in PERMISSIONS}
    permissions = sa.table(
        "permissions",
        sa.column("id", sa.Uuid()),
        sa.column("name", sa.String()),
        sa.column("description", sa.String()),
    )
    op.bulk_insert(
        permissions,
        [{"id": perm_ids[name], "name": name, "description": d} for name, d in PERMISSIONS],
    )
    roles = dict(op.get_bind().execute(sa.text("SELECT name, id FROM roles")).all())
    role_permissions = sa.table(
        "role_permissions", sa.column("role_id", sa.Uuid()), sa.column("permission_id", sa.Uuid())
    )
    op.bulk_insert(
        role_permissions,
        [
            {"role_id": roles[role], "permission_id": perm_ids[perm]}
            for role, perms in MATRIX.items()
            for perm in perms
        ],
    )


def downgrade() -> None:
    op.drop_table("role_permissions")
    op.drop_table("permissions")
