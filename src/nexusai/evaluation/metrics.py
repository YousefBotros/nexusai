"""Ranking metrics with the accepted relevance rule. Pure functions, no I/O.

Definitions (chunk-level relevance, document-level recall):

* Precision@K: relevant chunks in the top K, divided by K.
* Recall@K: expected sources with at least one relevant chunk in the top K, divided by the number
  of expected sources. A source is the unit of ground truth in the golden set.
* MRR: reciprocal of the rank of the first relevant chunk (0 when none is retrieved).
* NDCG@K: binary gains. DCG sums 1/log2(rank+1) over relevant chunks in the top K. The ideal DCG
  places min(K, number of expected sources) relevant items first. Scores are capped at 1.
"""

from __future__ import annotations

import math
import random
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from nexusai.evaluation.dataset import ExpectedSource


@dataclass(frozen=True)
class RankedChunk:
    """A retrieved chunk reduced to what the relevance rule needs."""

    document_id: str  # manifest identifier of the source document
    section: str | None


def normalize_section(label: str | None) -> str | None:
    """Canonical form of a section label, applied to expected AND retrieved labels (ADR-0009).

    NFKC, casefold, and collapsed whitespace. A null label stays null. Two labels are the same
    section exactly when their normalized forms are equal.
    """
    if label is None:
        return None
    collapsed = " ".join(unicodedata.normalize("NFKC", label).split())
    return collapsed.casefold()


def sections_match(expected: str | None, actual: str | None) -> bool:
    return normalize_section(expected) == normalize_section(actual)


def is_relevant(chunk: RankedChunk, sources: Sequence[ExpectedSource]) -> bool:
    for source in sources:
        if chunk.document_id != source.document_id:
            continue
        if source.section is None or sections_match(source.section, chunk.section):
            return True
    return False


def _relevance_flags(
    ranked: Sequence[RankedChunk], sources: Sequence[ExpectedSource], k: int
) -> list[bool]:
    return [is_relevant(chunk, sources) for chunk in ranked[:k]]


def precision_at_k(
    ranked: Sequence[RankedChunk], sources: Sequence[ExpectedSource], k: int
) -> float:
    _require_k(k)
    flags = _relevance_flags(ranked, sources, k)
    return sum(flags) / k


def recall_at_k(ranked: Sequence[RankedChunk], sources: Sequence[ExpectedSource], k: int) -> float:
    _require_k(k)
    if not sources:
        raise ValueError("recall needs at least one expected source")
    hit = 0
    for source in sources:
        if any(is_relevant(chunk, [source]) for chunk in ranked[:k]):
            hit += 1
    return hit / len(sources)


def reciprocal_rank(ranked: Sequence[RankedChunk], sources: Sequence[ExpectedSource]) -> float:
    for position, chunk in enumerate(ranked, start=1):
        if is_relevant(chunk, sources):
            return 1.0 / position
    return 0.0


def ndcg_at_k(ranked: Sequence[RankedChunk], sources: Sequence[ExpectedSource], k: int) -> float:
    _require_k(k)
    if not sources:
        raise ValueError("NDCG needs at least one expected source")
    flags = _relevance_flags(ranked, sources, k)
    dcg = sum(1.0 / math.log2(position + 1) for position, rel in enumerate(flags, start=1) if rel)
    ideal_hits = min(k, len(sources))
    idcg = sum(1.0 / math.log2(position + 1) for position in range(1, ideal_hits + 1))
    return min(1.0, dcg / idcg) if idcg else 0.0


def _require_k(k: int) -> None:
    if k < 1:
        raise ValueError("k must be at least 1")


def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank percentile, q in (0, 100]. Deterministic and easy to verify by hand."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]


def bootstrap_ci(
    values: Sequence[float],
    *,
    seed: int = 20260101,
    resamples: int = 2000,
    confidence: float = 0.95,
) -> tuple[float, float]:
    """Percentile bootstrap CI for the mean. Seeded, so reports are reproducible."""
    if not values:
        return (0.0, 0.0)
    rng = random.Random(seed)
    n = len(values)
    means = sorted(mean([values[rng.randrange(n)] for _ in range(n)]) for _ in range(resamples))
    alpha = (1 - confidence) / 2
    low = means[int(alpha * (resamples - 1))]
    high = means[int((1 - alpha) * (resamples - 1))]
    return (low, high)
