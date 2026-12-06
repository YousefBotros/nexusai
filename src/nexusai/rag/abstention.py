"""Abstention: decide from retrieval evidence first, and treat the model's own report as one input.

The policy never relies on the model's self-reported confidence alone. Thresholds default to
disabled, because they must be calibrated on the golden set before they mean anything.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from nexusai.rag.dense import RetrievedChunk


@dataclass(frozen=True)
class AbstentionPolicy:
    min_evidence_chunks: int = 1
    min_top_dense_score: float | None = None  # applies only to dense results (cosine scores)

    def __post_init__(self) -> None:
        if self.min_evidence_chunks < 0:
            raise ValueError("min_evidence_chunks cannot be negative")


@dataclass(frozen=True)
class AbstentionDecision:
    abstain: bool
    reason: str | None = None


def decide(
    policy: AbstentionPolicy,
    retrieved: Sequence[RetrievedChunk],
    *,
    model_marked_insufficient: bool = False,
) -> AbstentionDecision:
    if len(retrieved) < policy.min_evidence_chunks or not retrieved:
        return AbstentionDecision(True, "no_evidence")
    top = retrieved[0]
    if (
        policy.min_top_dense_score is not None
        and top.retriever == "dense"
        and top.score < policy.min_top_dense_score
    ):
        return AbstentionDecision(True, "low_relevance")
    if model_marked_insufficient:
        return AbstentionDecision(True, "model_reported_insufficient")
    return AbstentionDecision(False)
