"""Evaluation runs and their per-item results (P7-02).

Platform data, not tenant data: a run spans organizations and stores golden item IDs, scores and
the model's answer text, never user data. Every run records what produced it (git SHA, golden file
hash, models, configuration and prompt hashes) so two runs can be compared honestly.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from nexusai.db.base import Base, JSONType, TimestampMixin, UUIDPkMixin, check_in


class EvalRunStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class EvalRun(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "eval_runs"
    __table_args__ = (CheckConstraint(check_in("status", EvalRunStatus), name="status"),)

    label: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    golden_file: Mapped[str] = mapped_column(String(200), nullable=False)
    golden_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    n_items: Mapped[int] = mapped_column(Integer, nullable=False)
    git_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    models: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    prompt_hashes: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EvalResult(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "eval_results"
    __table_args__ = (UniqueConstraint("run_id", "item_id", name="uq_eval_results_run_item"),)

    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("eval_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    item_id: Mapped[str] = mapped_column(String(20), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    organization: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)  # answered/abstained/error
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False)
