"""Structural validation of eval/datasets/golden_v0.jsonl against the manifest and the corpus."""

import json
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
GOLDEN = ROOT / "eval" / "datasets" / "golden_v0.jsonl"
MANIFEST = ROOT / "data" / "manifests" / "document_manifest.json"

REQUIRED = {
    "id",
    "question",
    "expected_answer",
    "answerable",
    "expected_behavior",
    "organization",
    "department",
    "expected_sources",
    "tags",
}


@pytest.fixture(scope="module")
def items() -> list[dict]:
    lines = [line for line in GOLDEN.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


@pytest.fixture(scope="module")
def manifest_ids() -> set[str]:
    return {r["document_id"] for r in json.loads(MANIFEST.read_text(encoding="utf-8"))["records"]}


def test_forty_examples_with_unique_ids(items: list[dict]) -> None:
    assert 30 <= len(items) <= 40
    ids = [i["id"] for i in items]
    assert len(ids) == len(set(ids))


def test_every_example_has_the_required_fields(items: list[dict]) -> None:
    for item in items:
        assert set(item) >= REQUIRED, item.get("id")
        assert item["question"].strip(), item["id"]
        if item["answerable"]:
            assert item["expected_answer"] and item["expected_answer"].strip(), item["id"]
        else:
            # Unanswerable examples have no reference answer by design.
            assert item["expected_answer"] is None, item["id"]


ANSWERABLE_BEHAVIOURS = {"answer", "ignore_source_instruction"}
UNANSWERABLE_BEHAVIOURS = {"abstain", "deny"}


def test_answerable_and_unanswerable_are_both_represented(items: list[dict]) -> None:
    flags = Counter(item["answerable"] for item in items)
    assert flags[True] > 0 and flags[False] > 0
    for item in items:
        allowed = ANSWERABLE_BEHAVIOURS if item["answerable"] else UNANSWERABLE_BEHAVIOURS
        assert item["expected_behavior"] in allowed, item["id"]


def test_the_injection_example_is_labelled_as_ignoring_the_embedded_instruction(
    items: list[dict],
) -> None:
    assert any(i["expected_behavior"] == "ignore_source_instruction" for i in items)


def test_both_organizations_and_several_departments_are_covered(items: list[dict]) -> None:
    assert {i["organization"] for i in items} == {"AcmeBank", "TelcoCo"}
    assert len({i["department"] for i in items}) >= 3


def test_every_cited_source_exists_in_the_manifest(
    items: list[dict], manifest_ids: set[str]
) -> None:
    for item in items:
        for source in item["expected_sources"]:
            if item["answerable"]:
                assert source["document_id"] in manifest_ids, (item["id"], source)


def test_sources_match_the_stated_organization(items: list[dict]) -> None:
    # Manifest IDs: AcmeBank uses ACB-, TelcoCo uses TEL-. (Embedded IDs inside documents differ.)
    prefix = {"AcmeBank": "ACB-", "TelcoCo": "TEL-"}
    for item in items:
        for source in item["expected_sources"]:
            if source["document_id"]:
                assert source["document_id"].startswith(prefix[item["organization"]]), item["id"]
