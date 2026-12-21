"""Golden set v1 (P7-01) checked against the corpus itself, through the production parse, clean
and structure-chunking stages: a label that no chunk carries, or a number the cited text does not
contain, is a dataset bug that would silently cap a metric."""

from __future__ import annotations

import json
import re
from collections import Counter
from functools import cache
from pathlib import Path

import pytest

from nexusai.evaluation.dataset import CATEGORIES, GoldenItem, load_golden
from nexusai.evaluation.metrics import normalize_section
from nexusai.ingestion.pipeline import process_document

ROOT = Path(__file__).resolve().parents[3]
GOLDEN = ROOT / "eval" / "datasets" / "golden_v1.jsonl"
MANIFEST = ROOT / "data" / "manifests" / "document_manifest.json"
RECORDS = {r["document_id"]: r for r in json.loads(MANIFEST.read_text())["records"]}
ITEMS = load_golden(GOLDEN, require_category=True)
READABLE = {"ALL_EMPLOYEES", "PUBLIC"}
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


@cache
def chunks(document_id: str) -> tuple[tuple[str | None, str], ...]:
    path = ROOT / "data" / RECORDS[document_id]["relative_path"]
    processed = process_document(path.name, path.read_bytes(), strategy="structure")
    return tuple((c.section, c.text) for c in processed.chunks)


def by_id(item_id: str) -> GoldenItem:
    return next(i for i in ITEMS if i.id == item_id)


# v0 items corrected in v1 (AMD-045): G030 named two sections in one label no chunk carries.
CORRECTED = {"G030"}


def test_v1_has_about_ninety_items_and_keeps_every_v0_item() -> None:
    v0 = {i.id: i for i in load_golden(ROOT / "eval" / "datasets" / "golden_v0.jsonl")}

    assert 80 <= len(ITEMS) <= 100
    for item in ITEMS:
        if item.id in v0 and item.id not in CORRECTED:
            assert item.model_dump(exclude={"category"}) == v0[item.id].model_dump(
                exclude={"category"}
            )
    assert set(v0) <= {i.id for i in ITEMS}


def test_every_category_the_plan_names_is_covered() -> None:
    counts = Counter(i.category for i in ITEMS)

    assert set(counts) == set(CATEGORIES)
    for category in ("multi_hop", "tabular", "version_sensitive", "unanswerable"):
        assert counts[category] >= 5, category
    assert counts["permission_restricted"] >= 5
    assert counts["multi_turn"] >= 4


def test_both_organizations_and_all_three_departments_are_covered() -> None:
    assert {i.organization for i in ITEMS} == {"AcmeBank", "TelcoCo"}
    assert {i.department for i in ITEMS} == {"Finance", "HR", "IT"}


@pytest.mark.parametrize("item", [i for i in ITEMS if i.answerable], ids=lambda i: i.id)
def test_answerable_items_cite_current_documents_an_employee_can_read(item: GoldenItem) -> None:
    for source in item.expected_sources:
        record = RECORDS[source.document_id]
        assert record["organization"] == item.organization
        assert record["lifecycle_status"] == "CURRENT", source.document_id
        assert record["access_level"] in READABLE, source.document_id


@pytest.mark.parametrize(
    "item", [i for i in ITEMS if i.category == "permission_restricted"], ids=lambda i: i.id
)
def test_restricted_items_cite_only_documents_an_employee_cannot_read(item: GoldenItem) -> None:
    assert item.expected_behavior == "deny"
    for source in item.expected_sources:
        assert RECORDS[source.document_id]["access_level"] not in READABLE


@pytest.mark.parametrize(
    ("item", "document_id", "section"),
    [
        (i, s.document_id, s.section)
        for i in ITEMS
        if i.answerable
        for s in i.expected_sources
        if s.section is not None
    ],
    ids=lambda v: v.id if isinstance(v, GoldenItem) else str(v),
)
def test_every_expected_section_is_a_section_the_chunker_produces(
    item: GoldenItem, document_id: str, section: str
) -> None:
    labels = {normalize_section(label) for label, _ in chunks(document_id)}

    assert normalize_section(section) in labels, sorted(str(x) for x in labels)


@pytest.mark.parametrize(
    "item",
    [i for i in ITEMS if i.answerable and i.expected_sources and i.id >= "G041"],
    ids=lambda i: i.id,
)
def test_every_number_in_a_new_answer_appears_in_its_cited_text(item: GoldenItem) -> None:
    cited = " ".join(
        text
        for s in item.expected_sources
        for label, text in chunks(s.document_id)
        if s.section is None or normalize_section(label) == normalize_section(s.section)
    )
    found = {n.replace(",", "") for n in NUMBER.findall(cited)}
    for number in NUMBER.findall(item.expected_answer or ""):
        assert number.replace(",", "") in found, number


@pytest.mark.parametrize(
    "item", [i for i in ITEMS if i.category == "version_sensitive"], ids=lambda i: i.id
)
def test_version_items_name_the_document_they_must_not_use(item: GoldenItem) -> None:
    current = {s.document_id for s in item.expected_sources}
    for distractor in item.distractor_document_ids:
        assert distractor not in current
        assert RECORDS[distractor]["lifecycle_status"] in {"SUPERSEDED", "DRAFT"}


def test_unanswerable_items_have_no_sources_and_say_why() -> None:
    for item in (i for i in ITEMS if i.category == "unanswerable"):
        assert item.expected_behavior == "abstain"
        assert item.expected_sources == []
        assert item.reason


def test_v1_requires_a_category_on_every_item(tmp_path: Path) -> None:
    row = json.loads(GOLDEN.read_text().splitlines()[0])
    del row["category"]
    path = tmp_path / "golden.jsonl"
    path.write_text(json.dumps(row))

    with pytest.raises(ValueError, match="has no category"):
        load_golden(path, require_category=True)


def test_multi_turn_follow_ups_need_their_history() -> None:
    follow_up = by_id("G089")

    assert follow_up.question == "And in New York?"
    assert [t.role for t in follow_up.history] == ["user", "assistant"]
