"""Section matching: one normalization for expected and retrieved labels (ADR-0009)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nexusai.evaluation import metrics
from nexusai.evaluation.dataset import ExpectedSource, load_golden
from nexusai.evaluation.metrics import RankedChunk, normalize_section, sections_match

GOLDEN = Path(__file__).resolve().parents[3] / "eval" / "datasets" / "golden_v0.jsonl"


@pytest.mark.parametrize(
    ("expected", "actual"),
    [
        ("1. Petty Cash", "1. PETTY CASH"),  # casing: the observed real-corpus difference
        ("2. Corporate Cards", "2.   corporate   cards"),  # whitespace runs
        ("3. Frequency", "3.\tFrequency\n"),  # tabs and newlines
        ("ＡＢ 1", "ab 1"),  # NFKC compatibility characters
    ],
)
def test_labels_that_differ_only_in_case_or_whitespace_match(expected: str, actual: str) -> None:
    assert sections_match(expected, actual)


@pytest.mark.parametrize(
    ("expected", "actual"),
    [
        ("2. General Rules", "3. General Rules"),  # numbering is part of the label
        ("1. Limits", "1. Limit"),  # no fuzzy matching
        ("2. Backup Matrix", "2. Backup"),
        ("1. Limits", None),  # a chunk without a section never matches
    ],
)
def test_different_labels_do_not_match(expected: str, actual: str | None) -> None:
    assert not sections_match(expected, actual)


def test_normalization_is_applied_to_both_sides_identically() -> None:
    # Whichever side carries the odd casing, the outcome is the same.
    assert sections_match("1. Petty Cash", "1. petty cash") == sections_match(
        "1. petty cash", "1. Petty Cash"
    )


def test_normalization_is_idempotent() -> None:
    once = normalize_section("  2.  General   RULES ")
    assert normalize_section(once) == once


def test_null_stays_null() -> None:
    assert normalize_section(None) is None


def test_relevance_uses_the_normalized_section() -> None:
    source = ExpectedSource(document_id="ACB-FIN-011", section="1. Petty Cash", page=None)
    assert metrics.is_relevant(RankedChunk("ACB-FIN-011", "1. PETTY CASH"), [source])
    assert not metrics.is_relevant(RankedChunk("ACB-FIN-011", "2. Corporate Cards"), [source])


def test_a_source_without_a_section_still_accepts_any_section_of_the_document() -> None:
    source = ExpectedSource(document_id="TEL-IT-016", section=None, page=None)
    assert metrics.is_relevant(RankedChunk("TEL-IT-016", "anything"), [source])
    assert metrics.is_relevant(RankedChunk("TEL-IT-016", None), [source])


def test_g039_is_answerable_with_no_section_and_its_rationale_is_recorded() -> None:
    item = next(i for i in load_golden(GOLDEN) if i.id == "G039")
    assert item.answerable is True
    assert item.expected_sources[0].section is None
    assert item.reason and "rather than a document heading" in item.reason


def test_g037_stays_unanswerable_and_outside_the_retrieval_set() -> None:
    from nexusai.evaluation.dataset import retrieval_items

    items = load_golden(GOLDEN)
    g037 = next(i for i in items if i.id == "G037")
    assert g037.answerable is False
    assert "G037" not in {i.id for i in retrieval_items(items)}


def test_the_golden_file_still_has_forty_valid_items() -> None:
    lines = [line for line in GOLDEN.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 40
    assert all(json.loads(line)["id"] for line in lines)
    assert len(load_golden(GOLDEN)) == 40
