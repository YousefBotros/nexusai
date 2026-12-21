"""Provider usage with cost, and the usage:read permission (Phase 8, P8-02).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-21 14:24:25.117610
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literal, like 0007: a migration must not change when the application's constants do.
# tests/unit/test_permission_matrix.py checks 0007 plus these against the code.
PERMISSIONS = [("usage:read", "Read provider usage and cost")]
GRANTS = {"org_admin": ["usage:read"]}


def upgrade() -> None:
    op.create_table(
        "llm_usage",
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("request_id", sa.String(length=128), nullable=True),
        sa.Column("conversation_id", sa.Uuid(), nullable=True),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("provider", sa.String(length=20), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("operation", sa.String(length=20), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(precision=14, scale=8), nullable=True),
        sa.Column("price_version", sa.String(length=20), nullable=True),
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
        sa.CheckConstraint(
            "operation IN ('generate', 'embed', 'rerank')", name=op.f("ck_llm_usage_operation")
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_llm_usage_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_llm_usage")),
    )
    op.create_index(op.f("ix_llm_usage_org_id"), "llm_usage", ["org_id"], unique=False)
    op.create_index(
        "ix_llm_usage_org_id_created_at", "llm_usage", ["org_id", "created_at"], unique=False
    )
    op.create_index("ix_llm_usage_request_id", "llm_usage", ["request_id"], unique=False)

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
    op.drop_index("ix_llm_usage_request_id", table_name="llm_usage")
    op.drop_index("ix_llm_usage_org_id_created_at", table_name="llm_usage")
    op.drop_index(op.f("ix_llm_usage_org_id"), table_name="llm_usage")
    op.drop_table("llm_usage")
