"""Golden dataset loading and validation, on the real file and on malformed fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nexusai.evaluation.dataset import GoldenItem, load_golden, retrieval_items

ROOT = Path(__file__).resolve().parents[3]
GOLDEN = ROOT / "eval" / "datasets" / "golden_v0.jsonl"


def base(**overrides) -> dict:  # type: ignore[no-untyped-def]
    item = {
        "id": "T1",
        "question": "q?",
        "expected_answer": "a",
        "answerable": True,
        "expected_behavior": "answer",
        "organization": "AcmeBank",
        "department": "HR",
        "expected_sources": [{"document_id": "ACB-HR-001", "page": None, "section": "1"}],
        "tags": ["policy_lookup"],
    }
    item.update(overrides)
    return item


def write(tmp_path: Path, *items: dict) -> Path:
    path = tmp_path / "g.jsonl"
    path.write_text("\n".join(json.dumps(i) for i in items), encoding="utf-8")
    return path


def test_the_real_golden_file_is_valid() -> None:
    items = load_golden(GOLDEN)
    assert len(items) == 40
    assert len({i.id for i in items}) == 40


def test_retrieval_set_contains_only_answerable_items_with_sources() -> None:
    items = load_golden(GOLDEN)
    retrieval = retrieval_items(items)
    assert all(i.answerable and i.expected_sources for i in retrieval)
    assert len(retrieval) == 38


def test_optional_annotations_are_preserved() -> None:
    restricted = next(i for i in load_golden(GOLDEN) if i.id == "G037")
    assert restricted.access_level == "NAMED_RESTRICTED"
    assert restricted.reason == (
        "No explicit user grant is supplied in the evaluation context; retrieval must deny access."
    )


def test_a_valid_item_loads(tmp_path: Path) -> None:
    assert load_golden(write(tmp_path, base()))[0].id == "T1"


def test_unknown_fields_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="extra"):
        load_golden(write(tmp_path, base(typo_field=1)))


def test_answerable_items_need_an_answer(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="needs an expected answer"):
        load_golden(write(tmp_path, base(expected_answer=None)))


def test_unanswerable_items_must_not_carry_an_answer(tmp_path: Path) -> None:
    bad = base(answerable=False, expected_behavior="abstain", expected_answer="x")
    with pytest.raises(ValueError, match="must not carry"):
        load_golden(write(tmp_path, bad))


def test_behaviour_must_match_answerability(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="answerable item has behaviour"):
        load_golden(write(tmp_path, base(expected_behavior="abstain")))
    with pytest.raises(ValueError, match="unanswerable item has behaviour"):
        load_golden(
            write(
                tmp_path, base(answerable=False, expected_behavior="answer", expected_answer=None)
            )
        )


def test_organization_must_be_a_known_value(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        load_golden(write(tmp_path, base(organization="OtherCo")))


def test_duplicate_ids_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="duplicate id"):
        load_golden(write(tmp_path, base(), base()))


def test_malformed_json_names_the_line(tmp_path: Path) -> None:
    path = tmp_path / "g.jsonl"
    path.write_text(json.dumps(base()) + "\n{not json\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 2"):
        load_golden(path)


def test_the_model_rejects_empty_question_text() -> None:
    with pytest.raises(ValueError):
        GoldenItem.model_validate(base(question=""))
