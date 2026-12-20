import hashlib
import json
from collections import Counter
from pathlib import Path

from nexusai.ingestion.pipeline import process_document


def test_all_manifest_corpus_files_parse_and_chunk_without_duplicates() -> None:
    root = Path(__file__).resolve().parents[3]
    manifest = json.loads(
        (root / "data" / "manifests" / "document_manifest.json").read_text(encoding="utf-8")
    )
    records = manifest["records"]
    assert len(records) == 100

    formats: Counter[str] = Counter()
    hashes: set[tuple[str, str]] = set()
    for record in records:
        path = (root / "data" / record["relative_path"]).resolve()
        assert path.is_file()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        duplicate_key = (record["organization"], digest)
        assert duplicate_key not in hashes
        hashes.add(duplicate_key)

        processed = process_document(record["filename"], path.read_bytes())
        assert processed.chunks
        assert all(chunk.text.strip() for chunk in processed.chunks)
        formats[record["file_type"]] += 1

    assert formats == {"PDF": 29, "DOCX": 28, "CSV": 23, "TXT": 20}
