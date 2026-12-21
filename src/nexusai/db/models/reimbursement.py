"""Reimbursement requests (P6-02): the record that moves from draft to an ERP submission.

Status changes go through `nexusai.workflows.reimbursement.transition` only; the allowed graph is
defined there and mirrored by the CHECK constraint here.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from nexusai.db.base import JSONType, TenantModel, check_in


class ReimbursementStatus(StrEnum):
    DRAFT = "draft"
    VALIDATED = "validated"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    SUBMITTED = "submitted"
    COMPLETED = "completed"
    REJECTED = "rejected"
    FAILED = "failed"
    SUBMISSION_RETRYING = "submission_retrying"


class ReimbursementRequest(TenantModel):
    __tablename__ = "reimbursement_requests"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_reimbursement_requests_org_id_id"),
        # The key the ERP sees. One per request, fixed at creation, so every retry of the same
        # request reuses it and the ERP can never create a second record.
        UniqueConstraint("idempotency_key", name="uq_reimbursement_requests_idempotency_key"),
        ForeignKeyConstraint(
            ["org_id", "user_id"], ["users.org_id", "users.id"], name="fk_reimbursements_org_user"
        ),
        ForeignKeyConstraint(
            ["org_id", "department_id"],
            ["departments.org_id", "departments.id"],
            name="fk_reimbursements_org_department",
        ),
        ForeignKeyConstraint(
            ["org_id", "run_id"],
            ["workflow_runs.org_id", "workflow_runs.id"],
            name="fk_reimbursements_org_run",
        ),
        ForeignKeyConstraint(
            ["org_id", "approved_by"],
            ["users.org_id", "users.id"],
            name="fk_reimbursements_org_approver",
        ),
        CheckConstraint(check_in("status", ReimbursementStatus), name="status"),
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("submission_attempts >= 0", name="attempts_non_negative"),
        Index("ix_reimbursements_org_id_user_id_created_at", "org_id", "user_id", "created_at"),
        Index("ix_reimbursements_org_id_status", "org_id", "status"),
        # The duplicate-claim rule (P6-04) looks up the same person, date, amount and category.
        Index(
            "ix_reimbursements_duplicate_lookup",
            "org_id",
            "user_id",
            "expense_date",
            "amount",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    # The requester's department when the request was made: decides who may approve it.
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=ReimbursementStatus.DRAFT
    )
    category: Mapped[str] = mapped_column(String(100), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    expense_date: Mapped[date] = mapped_column(Date, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    # Receipt facts (P6-03): source type, document id, extracted totals. No receipt text.
    receipt: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    # Rule results (P6-04): rule ids, outcomes and numbers. Rewritten on each validation.
    validation: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    erp_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    submission_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # An error type or code from the last failed submission, never a payload.
    last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)
