"""Agent runs, their steps and their approvals (ADR-0011 decisions 2-4).

A run's id is also its LangGraph thread id. The checkpoint tables have no tenant column, so every
API path reaches a checkpoint only through an org-scoped `workflow_runs` row.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from nexusai.db.base import JSONType, TenantModel, check_in, partial


class RunStatus(StrEnum):
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    ABSTAINED = "abstained"
    CLARIFICATION_NEEDED = "clarification_needed"
    REFUSED = "refused"
    REJECTED = "rejected"
    FAILED = "failed"


class StepStatus(StrEnum):
    OK = "ok"
    FAILED = "failed"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class WorkflowRun(TenantModel):
    __tablename__ = "workflow_runs"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_workflow_runs_org_id_id"),
        ForeignKeyConstraint(
            ["org_id", "user_id"], ["users.org_id", "users.id"], name="fk_workflow_runs_org_user"
        ),
        ForeignKeyConstraint(
            ["org_id", "conversation_id"],
            ["conversations.org_id", "conversations.id"],
            name="fk_workflow_runs_org_conversation",
        ),
        CheckConstraint(check_in("status", RunStatus), name="status"),
        Index("ix_workflow_runs_org_id_user_id_created_at", "org_id", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default=RunStatus.RUNNING)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    intent: Mapped[str | None] = mapped_column(String(30), nullable=True)
    reply: Mapped[str | None] = mapped_column(Text, nullable=True)
    citations: Mapped[list[Any]] = mapped_column(JSONType, default=list, nullable=False)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class WorkflowStep(TenantModel):
    """One executed graph node. `summary` holds names, counts and outcomes, never content."""

    __tablename__ = "workflow_steps"
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "run_id"],
            ["workflow_runs.org_id", "workflow_runs.id"],
            name="fk_workflow_steps_org_run",
            ondelete="CASCADE",
        ),
        CheckConstraint(check_in("status", StepStatus), name="status"),
        Index("ix_workflow_steps_run_id_seq", "run_id", "seq"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    # The run's step counter after this node: orders steps even when timestamps tie.
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    node: Mapped[str] = mapped_column(String(50), nullable=False)
    tool: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    summary: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Approval(TenantModel):
    __tablename__ = "approvals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "run_id"],
            ["workflow_runs.org_id", "workflow_runs.id"],
            name="fk_approvals_org_run",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["org_id", "decided_by"], ["users.org_id", "users.id"], name="fk_approvals_org_decider"
        ),
        CheckConstraint(check_in("status", ApprovalStatus), name="status"),
        # A paused run waits on exactly one decision.
        Index(
            "uq_approvals_run_id_pending",
            "run_id",
            unique=True,
            **partial("status = 'pending'"),
        ),
        Index("ix_approvals_org_id_status", "org_id", "status"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    step_id: Mapped[str] = mapped_column(String(16), nullable=False)
    tool: Mapped[str] = mapped_column(String(64), nullable=False)
    # What will run if approved: the tool name and its validated arguments, shown to the approver.
    action: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=ApprovalStatus.PENDING)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
