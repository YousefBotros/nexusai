"""Reimbursement requests and their state machine (Phase 6, P6-02).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-21 06:49:26.562358
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "reimbursement_requests",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("department_id", sa.Uuid(), nullable=True),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=30), nullable=False),
        sa.Column("category", sa.String(length=100), nullable=False),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("expense_date", sa.Date(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column(
            "receipt",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=True,
        ),
        sa.Column(
            "validation",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("approved_by", sa.Uuid(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("erp_id", sa.String(length=64), nullable=True),
        sa.Column("submission_attempts", sa.Integer(), nullable=False),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=200), nullable=True),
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
            "status IN ('draft', 'validated', 'pending_approval', 'approved', 'submitted', 'completed', 'rejected', 'failed', 'submission_retrying')",
            name=op.f("ck_reimbursement_requests_status"),
        ),
        sa.CheckConstraint("amount > 0", name=op.f("ck_reimbursement_requests_amount_positive")),
        sa.CheckConstraint(
            "submission_attempts >= 0", name=op.f("ck_reimbursement_requests_attempts_non_negative")
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "approved_by"],
            ["users.org_id", "users.id"],
            name="fk_reimbursements_org_approver",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "department_id"],
            ["departments.org_id", "departments.id"],
            name="fk_reimbursements_org_department",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "run_id"],
            ["workflow_runs.org_id", "workflow_runs.id"],
            name="fk_reimbursements_org_run",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "user_id"], ["users.org_id", "users.id"], name="fk_reimbursements_org_user"
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_reimbursement_requests_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reimbursement_requests")),
        sa.UniqueConstraint("idempotency_key", name="uq_reimbursement_requests_idempotency_key"),
        sa.UniqueConstraint("org_id", "id", name="uq_reimbursement_requests_org_id_id"),
    )
    op.create_index(
        op.f("ix_reimbursement_requests_org_id"), "reimbursement_requests", ["org_id"], unique=False
    )
    op.create_index(
        "ix_reimbursements_duplicate_lookup",
        "reimbursement_requests",
        ["org_id", "user_id", "expense_date", "amount"],
        unique=False,
    )
    op.create_index(
        "ix_reimbursements_org_id_status",
        "reimbursement_requests",
        ["org_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_reimbursements_org_id_user_id_created_at",
        "reimbursement_requests",
        ["org_id", "user_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_reimbursements_org_id_user_id_created_at", table_name="reimbursement_requests"
    )
    op.drop_index("ix_reimbursements_org_id_status", table_name="reimbursement_requests")
    op.drop_index("ix_reimbursements_duplicate_lookup", table_name="reimbursement_requests")
    op.drop_index(op.f("ix_reimbursement_requests_org_id"), table_name="reimbursement_requests")
    op.drop_table("reimbursement_requests")
