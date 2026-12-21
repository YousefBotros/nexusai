"""Provider usage and its cost (P8-02): one row per model, embedding or rerank call.

Rows carry the ids of the request, conversation or agent run that caused the call, so a cost can
be traced back to its request and its log lines (P8-01). `cost_usd` is computed when the row is
written, with the price table version named in `price_version`. A later price change never
rewrites history. A model missing from the table gets a NULL cost, which shows up as unpriced
instead of free.
"""

import uuid
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import CheckConstraint, Index, Integer, Numeric, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from nexusai.db.base import TenantModel, check_in


class UsageOperation(StrEnum):
    GENERATE = "generate"  # a chat-model completion
    EMBED = "embed"
    RERANK = "rerank"


class LlmUsage(TenantModel):
    __tablename__ = "llm_usage"
    __table_args__ = (
        Index("ix_llm_usage_org_id_created_at", "org_id", "created_at"),
        Index("ix_llm_usage_request_id", "request_id"),
        CheckConstraint(check_in("operation", UsageOperation), name="operation"),
    )

    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    operation: Mapped[str] = mapped_column(String(20), nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 8), nullable=True)
    price_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
