"""Evaluation runner: any search function over the golden set, with metrics and latency.

The runner is independent of the retrieval implementation. It takes a search callable that
returns ranked chunks for a question. Every report records which embedder produced it, and reports
that were not produced by live retrieval are labelled as such.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from nexusai.evaluation import metrics
from nexusai.evaluation.dataset import GoldenItem
from nexusai.evaluation.metrics import RankedChunk

SearchFn = Callable[[GoldenItem], Sequence[RankedChunk]]
Label = Literal["live", "validation-only"]


@dataclass
class QuestionResult:
    id: str
    organization: str
    precision_at_5: float
    recall_at_5: float
    reciprocal_rank: float
    ndcg_at_10: float
    latency_ms: float
    top_document_ids: list[str] = field(default_factory=list)


@dataclass
class Report:
    config: str
    label: Label
    embedder: str
    created_at: str
    questions: list[QuestionResult]
    summary: dict[str, Any]

    def to_json(self) -> str:
        payload = {
            "config": self.config,
            "label": self.label,
            "embedder": self.embedder,
            "created_at": self.created_at,
            "n_questions": len(self.questions),
            "summary": self.summary,
            "questions": [q.__dict__ for q in self.questions],
        }
        return json.dumps(payload, indent=2, ensure_ascii=False)


def evaluate(
    items: Sequence[GoldenItem],
    search: SearchFn,
    *,
    config: str,
    label: Label,
    embedder: str,
    pool_k: int = 10,
) -> Report:
    """Score a search function on the retrieval items. Unanswerable items are not scored here."""
    scored = [i for i in items if i.answerable and i.expected_sources]
    if not scored:
        raise ValueError("no answerable items with expected sources to evaluate")
    results: list[QuestionResult] = []
    for item in scored:
        started = time.perf_counter()
        ranked = list(search(item))[:pool_k]
        latency_ms = (time.perf_counter() - started) * 1000
        sources = item.expected_sources
        results.append(
            QuestionResult(
                id=item.id,
                organization=item.organization,
                precision_at_5=metrics.precision_at_k(ranked, sources, 5),
                recall_at_5=metrics.recall_at_k(ranked, sources, 5),
                reciprocal_rank=metrics.reciprocal_rank(ranked, sources),
                ndcg_at_10=metrics.ndcg_at_k(ranked, sources, 10),
                latency_ms=latency_ms,
                top_document_ids=[c.document_id for c in ranked[:5]],
            )
        )
    return Report(
        config=config,
        label=label,
        embedder=embedder,
        created_at=datetime.now(UTC).isoformat(),
        questions=results,
        summary=summarise(results),
    )


def summarise(results: Sequence[QuestionResult]) -> dict[str, Any]:
    def stat(name: str, values: list[float]) -> dict[str, float]:
        low, high = metrics.bootstrap_ci(values)
        return {"mean": metrics.mean(values), "ci95_low": low, "ci95_high": high}

    latencies = [r.latency_ms for r in results]
    return {
        "precision_at_5": stat("p5", [r.precision_at_5 for r in results]),
        "recall_at_5": stat("r5", [r.recall_at_5 for r in results]),
        "mrr": stat("mrr", [r.reciprocal_rank for r in results]),
        "ndcg_at_10": stat("ndcg10", [r.ndcg_at_10 for r in results]),
        "latency_ms": {
            "p50": metrics.percentile(latencies, 50),
            "p95": metrics.percentile(latencies, 95),
        },
    }


def write_report(report: Report, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report.to_json(), encoding="utf-8")
