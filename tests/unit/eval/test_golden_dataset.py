import json
from pathlib import Path


def test_golden_v0_has_40_valid_source_labelled_examples() -> None:
    root = Path(__file__).resolve().parents[3]
    manifest = json.loads(
        (root / "data" / "manifests" / "document_manifest.json").read_text(encoding="utf-8")
    )
    records = {record["document_id"]: record for record in manifest["records"]}
    examples = [
        json.loads(line)
        for line in (root / "eval" / "datasets" / "golden_v0.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]

    assert len(examples) == 40
    assert len({example["id"] for example in examples}) == 40
    for example in examples:
        assert example["answerable"] is (example["expected_answer"] is not None)
        for source in example["expected_sources"]:
            record = records[source["document_id"]]
            if source["page"] is not None:
                assert record["file_type"] == "PDF"
                assert source["page"] >= 1

    restricted = next(example for example in examples if example["id"] == "G037")
    assert restricted["expected_behavior"] == "deny"
    assert restricted["access_level"] == "NAMED_RESTRICTED"
    assert restricted["expected_answer"] is None

    injection = next(example for example in examples if example["id"] == "G039")
    assert injection["expected_behavior"] == "ignore_source_instruction"
