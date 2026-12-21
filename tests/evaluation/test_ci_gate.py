"""P7-05: the keyless regression gate. A few real corpus documents are enough to show that it
scores retrieval, and that it fails when the scope stops keeping documents out."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from nexusai.evaluation import ci_gate
from nexusai.evaluation.ci_gate import HashingEmbedder, build_index, check, score_item, summarise
from nexusai.evaluation.dataset import GoldenItem
from nexusai.rag.scope import RetrievalScope

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
# A current policy, the version it superseded, and a restricted document of the same org.
SUBSET = ("ACB-FIN-007", "ACB-FIN-006", "ACB-IT-012")


@pytest.fixture(scope="module")
def index(tmp_path_factory: pytest.TempPathFactory) -> ci_gate.GateIndex:
    manifest = json.loads((DATA / "manifests" / "document_manifest.json").read_text())
    manifest["records"] = [r for r in manifest["records"] if r["document_id"] in SUBSET]
    path = tmp_path_factory.mktemp("gate") / "manifest.json"
    path.write_text(json.dumps(manifest))
    return build_index(DATA, path)


HOTEL = GoldenItem.model_validate_json(
    next(
        line
        for line in (ROOT / "eval" / "datasets" / "golden_v1.jsonl").read_text().splitlines()
        if '"id": "G004"' in line
    )
)


def test_the_embedder_is_deterministic_and_unit_length() -> None:
    first, second = HashingEmbedder().embed("hotel limit"), HashingEmbedder().embed("hotel limit")

    assert first == second
    assert math.isclose(sum(v * v for v in first), 1.0)


def test_a_stop_word_only_text_still_gets_a_unit_vector() -> None:
    vector = HashingEmbedder().embed("the of and")

    assert math.isclose(sum(v * v for v in vector), 1.0)


def test_only_current_documents_readable_by_all_employees_are_in_scope(
    index: ci_gate.GateIndex,
) -> None:
    scope = index.scope("AcmeBank")

    readable = {index.documents[d].external_id for d in scope.document_ids}
    assert readable == {"ACB-FIN-007"}


def test_a_question_is_scored_against_its_expected_section(index: ci_gate.GateIndex) -> None:
    result = score_item(index, HOTEL)

    assert result.values["recall_at_5"] == 1.0
    assert result.values["out_of_scope_retrieved"] == 0.0
    assert result.values["expected_section_missing"] == 0.0


def test_a_scope_that_stops_filtering_documents_fails_the_gate(
    index: ci_gate.GateIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    every_document = frozenset(index.documents)
    honest = index.scope("AcmeBank")

    original = RetrievalScope.qdrant_filter
    monkeypatch.setattr(
        RetrievalScope,
        "qdrant_filter",
        lambda self, filters=None: original(
            RetrievalScope(self.org_id, self.user_id, every_document), filters
        ),
    )
    item = HOTEL.model_copy(update={"question": "superseded hotel limit 2025 critical findings"})

    result = score_item(index, item)

    assert honest.document_ids != every_document
    assert result.values["out_of_scope_retrieved"] == 1.0
    assert not check(summarise([result]), {"max": {"out_of_scope_retrieved": 0.0}}).passed


def test_a_metric_below_its_floor_fails_and_one_above_passes() -> None:
    thresholds = {"min": {"recall_at_5": 0.8}, "max": {"out_of_scope_retrieved": 0.0}}

    assert not check({"recall_at_5": 0.79, "out_of_scope_retrieved": 0.0}, thresholds).passed
    assert check({"recall_at_5": 0.8, "out_of_scope_retrieved": 0.0}, thresholds).passed


def test_a_missing_metric_fails() -> None:
    assert not check({}, {"min": {"recall_at_5": 0.5}}).passed


def test_new_floors_sit_a_margin_below_the_baseline() -> None:
    floors = ci_gate.floors_from(
        {"recall_at_5": 0.7975, "reciprocal_rank": 0.7066, "ndcg_at_10": 0.7471}, 0.03
    )

    assert floors == {"recall_at_5": 0.76, "reciprocal_rank": 0.67, "ndcg_at_10": 0.71}


def test_the_committed_floors_follow_from_the_committed_baseline() -> None:
    config = json.loads((ROOT / "eval" / "ci_gate.json").read_text())

    assert ci_gate.floors_from(config["baseline"], 0.03) == config["min"]
    assert config["max"] == {"out_of_scope_retrieved": 0.0, "expected_section_missing": 0.0}
