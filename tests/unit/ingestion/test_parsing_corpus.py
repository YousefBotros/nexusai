"""Parsers against the real synthetic corpus (read-only). Skipped if the corpus is absent."""

from collections import Counter
from pathlib import Path

import docx
import pytest

from nexusai.ingestion import ParseError, TableBlock, TextBlock, parse_document

CORPUS = Path(__file__).resolve().parents[3] / "data" / "source_documents"
FILES = sorted(CORPUS.glob("*/*/*")) if CORPUS.exists() else []

pytestmark = pytest.mark.skipif(not FILES, reason="synthetic corpus not present")


@pytest.fixture(scope="module")
def parsed() -> dict[str, object]:
    results: dict[str, object] = {}
    for path in FILES:
        results[path.name] = parse_document(path.name, path.read_bytes())
    return results


def test_all_100_documents_parse_without_error(parsed: dict[str, object]) -> None:
    assert len(parsed) == 100
    assert Counter(name.rsplit(".", 1)[1] for name in parsed) == {
        "pdf": 29,
        "docx": 28,
        "txt": 20,
        "csv": 23,
    }


def test_every_parsed_document_has_content(parsed: dict[str, object]) -> None:
    for name, doc in parsed.items():
        assert doc.blocks, name  # type: ignore[attr-defined]


def test_pdf_page_total_matches_the_corpus(parsed: dict[str, object]) -> None:
    pages = sum(d.page_count for n, d in parsed.items() if n.endswith(".pdf"))  # type: ignore[attr-defined]
    assert pages == 56


def test_docx_table_total_matches_python_docx(parsed: dict[str, object]) -> None:
    expected = sum(len(docx.Document(p).tables) for p in FILES if p.suffix == ".docx")
    actual = sum(
        isinstance(b, TableBlock)
        for n, d in parsed.items()
        if n.endswith(".docx")
        for b in d.blocks  # type: ignore[attr-defined]
    )
    assert expected == 53 and actual == 53


def test_docx_cell_grid_matches_python_docx_reading(parsed: dict[str, object]) -> None:
    """Independent cross-check: our grid equals python-docx's cell text, table by table."""
    for path in FILES:
        if path.suffix != ".docx":
            continue
        ours = [b.rows for b in parsed[path.name].blocks if isinstance(b, TableBlock)]  # type: ignore[attr-defined]
        theirs = [
            tuple(tuple(cell.text for cell in row.cells) for row in table.rows)
            for table in docx.Document(path).tables
        ]
        assert ours == theirs, path.name


def test_docx_paragraph_count_matches_python_docx_reading(parsed: dict[str, object]) -> None:
    for path in FILES:
        if path.suffix != ".docx":
            continue
        ours = [b.text for b in parsed[path.name].blocks if isinstance(b, TextBlock)]  # type: ignore[attr-defined]
        theirs = [p.text for p in docx.Document(path).paragraphs if p.text.strip()]
        assert ours == theirs, path.name


def test_every_csv_keeps_its_preamble_out_of_the_rows(parsed: dict[str, object]) -> None:
    for name, doc in parsed.items():
        if not name.endswith(".csv"):
            continue
        assert doc.comments, name  # type: ignore[attr-defined]
        table = doc.blocks[0]  # type: ignore[attr-defined]
        assert isinstance(table, TableBlock)
        assert table.columns and not any(r and r[0].startswith("#") for r in table.rows), name


def test_no_document_reports_a_warning_on_this_corpus(parsed: dict[str, object]) -> None:
    noisy = {n: d.warnings for n, d in parsed.items() if d.warnings}  # type: ignore[attr-defined]
    assert noisy == {}


def test_parse_errors_are_not_raised_for_corpus(parsed: dict[str, object]) -> None:
    assert not any(isinstance(v, ParseError) for v in parsed.values())
