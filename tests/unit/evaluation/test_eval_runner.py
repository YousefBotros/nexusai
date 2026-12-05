"""The runner over a known search function: every number checked against a hand calculation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nexusai.evaluation.dataset import GoldenItem, load_golden
from nexusai.evaluation.metrics import RankedChunk
from nexusai.evaluation.runner import evaluate, write_report


def item(item_id: str, doc: str, section: str | None, *, answerable: bool = True) -> GoldenItem:
    return GoldenItem.model_validate(
        {
            "id": item_id,
            "question": "q",
            "expected_answer": "a" if answerable else None,
            "answerable": answerable,
            "expected_behavior": "answer" if answerable else "abstain",
            "organization": "AcmeBank",
            "department": "HR",
            "expected_sources": [{"document_id": doc, "page": None, "section": section}]
            if answerable
            else [],
            "tags": [],
        }
    )


def perfect(question: GoldenItem) -> list[RankedChunk]:
    source = question.expected_sources[0]
    return [RankedChunk(source.document_id, source.section)] + [RankedChunk("OTHER", None)] * 9


def miss(question: GoldenItem) -> list[RankedChunk]:
    return [RankedChunk("OTHER", None)] * 10


def test_a_perfect_search_scores_one_on_every_metric() -> None:
    items = [item("A", "ACB-HR-001", "1"), item("B", "ACB-FIN-007", "2")]
    report = evaluate(items, perfect, config="oracle", label="validation-only", embedder="none")
    assert [q.precision_at_5 for q in report.questions] == [0.2, 0.2]  # one relevant of five
    assert [q.recall_at_5 for q in report.questions] == [1.0, 1.0]
    assert [q.reciprocal_rank for q in report.questions] == [1.0, 1.0]
    assert report.summary["mrr"]["mean"] == 1.0
    assert report.summary["recall_at_5"]["mean"] == 1.0


def test_a_missing_search_scores_zero_on_recall_and_rank() -> None:
    items = [item("A", "ACB-HR-001", "1")]
    report = evaluate(items, miss, config="null", label="validation-only", embedder="none")
    q = report.questions[0]
    assert (q.precision_at_5, q.recall_at_5, q.reciprocal_rank, q.ndcg_at_10) == (
        0.0,
        0.0,
        0.0,
        0.0,
    )


def test_unanswerable_items_are_not_scored() -> None:
    items = [item("A", "ACB-HR-001", "1"), item("U", "", None, answerable=False)]
    report = evaluate(items, perfect, config="oracle", label="validation-only", embedder="none")
    assert [q.id for q in report.questions] == ["A"]


def test_evaluating_with_nothing_scoreable_is_refused() -> None:
    with pytest.raises(ValueError):
        evaluate(
            [item("U", "", None, answerable=False)],
            perfect,
            config="c",
            label="validation-only",
            embedder="none",
        )


def test_the_report_records_its_label_and_embedder(tmp_path: Path) -> None:
    report = evaluate(
        [item("A", "ACB-HR-001", "1")],
        perfect,
        config="oracle",
        label="validation-only",
        embedder="none",
    )
    path = tmp_path / "r.json"
    write_report(report, path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["label"] == "validation-only"
    assert data["embedder"] == "none"
    assert data["n_questions"] == 1
    assert "ci95_low" in data["summary"]["mrr"]


def test_the_report_marks_nothing_as_live_unless_it_was(tmp_path: Path) -> None:
    report = evaluate(
        [item("A", "ACB-HR-001", "1")],
        perfect,
        config="oracle",
        label="validation-only",
        embedder="none",
    )
    assert report.label != "live"


def test_latency_is_recorded_per_question() -> None:
    report = evaluate(
        [item("A", "ACB-HR-001", "1")],
        perfect,
        config="oracle",
        label="validation-only",
        embedder="none",
    )
    assert report.questions[0].latency_ms >= 0
    assert set(report.summary["latency_ms"]) == {"p50", "p95"}


def test_the_real_golden_set_can_be_evaluated_with_any_search(tmp_path: Path) -> None:
    golden = Path(__file__).resolve().parents[3] / "eval" / "datasets" / "golden_v0.jsonl"
    items = load_golden(golden)
    report = evaluate(items, miss, config="null", label="validation-only", embedder="none")
    assert len(report.questions) == 38
