"""Metrics on hand-computed examples. Every expected value below was worked out by hand."""

from __future__ import annotations

import math

import pytest

from nexusai.evaluation import metrics
from nexusai.evaluation.dataset import ExpectedSource
from nexusai.evaluation.metrics import RankedChunk


def chunk(doc: str, section: str | None = None) -> RankedChunk:
    return RankedChunk(document_id=doc, section=section)


A = ExpectedSource(document_id="ACB-FIN-007", section="2. General Rules", page=None)
B = ExpectedSource(document_id="ACB-HR-001", section=None, page=None)


def test_relevance_requires_the_document_to_match() -> None:
    assert metrics.is_relevant(chunk("ACB-FIN-007", "2. General Rules"), [A])
    assert not metrics.is_relevant(chunk("ACB-FIN-008", "2. General Rules"), [A])


def test_relevance_requires_the_section_when_one_is_expected() -> None:
    assert not metrics.is_relevant(chunk("ACB-FIN-007", "3. Limits"), [A])
    assert not metrics.is_relevant(chunk("ACB-FIN-007", None), [A])


def test_relevance_accepts_any_section_when_none_is_expected() -> None:
    assert metrics.is_relevant(chunk("ACB-HR-001", "anything"), [B])
    assert metrics.is_relevant(chunk("ACB-HR-001", None), [B])


# ranking: relevant at positions 1 and 3 among 5 chunks, one expected source
RANKED = [
    chunk("ACB-FIN-007", "2. General Rules"),
    chunk("X"),
    chunk("ACB-FIN-007", "2. General Rules"),
    chunk("Y"),
    chunk("Z"),
]


def test_precision_at_five_counts_relevant_chunks_over_five() -> None:
    assert metrics.precision_at_k(RANKED, [A], 5) == pytest.approx(2 / 5)


def test_precision_at_three_uses_the_first_three_positions() -> None:
    assert metrics.precision_at_k(RANKED, [A], 3) == pytest.approx(2 / 3)


def test_recall_is_the_fraction_of_expected_sources_hit() -> None:
    assert metrics.recall_at_k(RANKED, [A], 5) == 1.0
    assert metrics.recall_at_k(RANKED, [A, B], 5) == 0.5  # B never appears


def test_recall_misses_a_source_outside_the_cutoff() -> None:
    late = [chunk("X"), chunk("Y"), chunk("ACB-FIN-007", "2. General Rules")]
    assert metrics.recall_at_k(late, [A], 2) == 0.0
    assert metrics.recall_at_k(late, [A], 3) == 1.0


def test_reciprocal_rank_uses_the_first_relevant_position() -> None:
    assert metrics.reciprocal_rank(RANKED, [A]) == 1.0
    assert (
        metrics.reciprocal_rank([chunk("X"), chunk("ACB-FIN-007", "2. General Rules")], [A]) == 0.5
    )


def test_reciprocal_rank_is_zero_when_nothing_relevant_is_retrieved() -> None:
    assert metrics.reciprocal_rank([chunk("X"), chunk("Y")], [A]) == 0.0


def test_ndcg_matches_the_hand_computed_value() -> None:
    # Relevant at ranks 1 and 3. DCG = 1/log2(2) + 1/log2(4) = 1.5.
    # One expected source, so the ideal DCG is 1/log2(2) = 1.0, and the result is capped at 1.0.
    assert metrics.ndcg_at_k(RANKED, [A], 10) == pytest.approx(1.0)


def test_ndcg_with_two_sources_is_discounted_when_the_second_is_missing() -> None:
    # Two expected sources, only A retrieved at ranks 1 and 3.
    # DCG = 1 + 0.5 = 1.5. Ideal = 1 + 1/log2(3) = 1.6309...
    expected = 1.5 / (1 + 1 / math.log2(3))
    assert metrics.ndcg_at_k(RANKED, [A, B], 10) == pytest.approx(expected)


def test_ndcg_rewards_relevance_placed_first() -> None:
    early = [chunk("ACB-FIN-007", "2. General Rules"), chunk("X")]
    late = [chunk("X"), chunk("ACB-FIN-007", "2. General Rules")]
    assert metrics.ndcg_at_k(early, [A], 10) > metrics.ndcg_at_k(late, [A], 10)


@pytest.mark.parametrize("fn", [metrics.precision_at_k, metrics.ndcg_at_k])
def test_k_must_be_positive(fn) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError):
        fn(RANKED, [A], 0)


def test_recall_and_ndcg_need_at_least_one_expected_source() -> None:
    with pytest.raises(ValueError):
        metrics.recall_at_k(RANKED, [], 5)
    with pytest.raises(ValueError):
        metrics.ndcg_at_k(RANKED, [], 5)


def test_percentile_uses_nearest_rank() -> None:
    values = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert metrics.percentile(values, 50) == 30.0
    assert metrics.percentile(values, 95) == 50.0
    assert metrics.percentile([], 95) == 0.0


def test_bootstrap_interval_is_reproducible_and_brackets_the_mean() -> None:
    values = [0.0, 1.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0]
    first = metrics.bootstrap_ci(values)
    assert first == metrics.bootstrap_ci(values)  # same seed, same interval
    assert first[0] <= metrics.mean(values) <= first[1]


def test_bootstrap_of_constant_values_is_degenerate() -> None:
    assert metrics.bootstrap_ci([0.5, 0.5, 0.5]) == (0.5, 0.5)
