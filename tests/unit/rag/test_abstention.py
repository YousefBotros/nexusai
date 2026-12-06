"""Abstention: retrieval evidence decides first, and the model's own report is one input only."""

from __future__ import annotations

import uuid

import pytest

from nexusai.rag.abstention import AbstentionPolicy, decide
from nexusai.rag.dense import RetrievedChunk


def chunk(score: float, retriever: str = "dense") -> RetrievedChunk:
    return RetrievedChunk(
        point_id=str(uuid.uuid4()),
        org_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        chunk_index=0,
        page=None,
        section=None,
        text="t",
        score=score,
        retriever=retriever,
    )


def test_no_retrieved_evidence_abstains() -> None:
    decision = decide(AbstentionPolicy(), [])
    assert decision.abstain and decision.reason == "no_evidence"


def test_too_little_evidence_abstains() -> None:
    decision = decide(AbstentionPolicy(min_evidence_chunks=3), [chunk(0.9), chunk(0.8)])
    assert decision.abstain and decision.reason == "no_evidence"


def test_low_dense_relevance_abstains_when_a_threshold_is_set() -> None:
    decision = decide(AbstentionPolicy(min_top_dense_score=0.6), [chunk(0.4)])
    assert decision.abstain and decision.reason == "low_relevance"


def test_the_score_threshold_does_not_apply_to_fused_scores() -> None:
    # RRF scores are rank-based, not cosine similarities, so a cosine threshold must not judge them.
    decision = decide(AbstentionPolicy(min_top_dense_score=0.6), [chunk(0.01, retriever="hybrid")])
    assert not decision.abstain


def test_disabled_thresholds_never_abstain_on_score_alone() -> None:
    assert not decide(AbstentionPolicy(), [chunk(0.0)]).abstain


def test_the_model_report_alone_can_cause_abstention() -> None:
    decision = decide(AbstentionPolicy(), [chunk(0.9)], model_marked_insufficient=True)
    assert decision.abstain and decision.reason == "model_reported_insufficient"


def test_good_evidence_and_no_model_objection_proceeds() -> None:
    assert not decide(AbstentionPolicy(min_top_dense_score=0.5), [chunk(0.9)]).abstain


def test_a_negative_minimum_is_refused() -> None:
    with pytest.raises(ValueError):
        AbstentionPolicy(min_evidence_chunks=-1)
