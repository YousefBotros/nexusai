"""Pipeline behaviour: structure, immutability, idempotency, accounting and the real corpus."""

import copy
from pathlib import Path

import pytest

from nexusai.core.constants import FileType
from nexusai.ingestion import (
    EmptyDocumentError,
    ParsedDocument,
    TableBlock,
    TextBlock,
    parse_document,
)
from nexusai.ingestion.cleaning import clean_document

CORPUS = Path(__file__).resolve().parents[3] / "data" / "source_documents"


def banner_pdf() -> ParsedDocument:
    banner = ["AcmeBank  |  INTERNAL", "ACB-FIN-BUD-026  |  vFinal Page {n}", "AcmeBank"]
    pages = []
    for n in (1, 2):
        lines = [b.format(n=n) for b in banner] + [f"Body   text  number {n}.", f"Closing {n}."]
        pages.append("\n".join(lines))
    return ParsedDocument(
        file_type=FileType.PDF,
        blocks=tuple(TextBlock(text=t, page=i) for i, t in enumerate(pages, start=1)),
        page_count=2,
        empty_pages=(3,),
    )


def mixed_document() -> ParsedDocument:
    return ParsedDocument(
        file_type=FileType.DOCX,
        blocks=(
            TextBlock(text="  Opening\u00a0 paragraph.  "),
            TableBlock(rows=(("Limit ", "Meals\u00a0EUR"), ("Daily", " 50 "))),
            TextBlock(text="Closing\r\nparagraph."),
        ),
        warnings=("nested table inside a cell was not extracted",),
    )


def test_block_types_order_and_pages_are_preserved() -> None:
    cleaned = clean_document(banner_pdf()).document
    assert [b.page for b in cleaned.blocks] == [1, 2]
    assert all(isinstance(b, TextBlock) for b in cleaned.blocks)
    assert cleaned.page_count == 2
    assert cleaned.empty_pages == (3,)


def test_table_grid_and_columns_are_preserved_and_only_normalized() -> None:
    cleaned = clean_document(mixed_document()).document
    table = cleaned.blocks[1]
    assert isinstance(table, TableBlock)
    assert table.rows == (("Limit", "Meals EUR"), ("Daily", "50"))
    assert len(table.rows) == 2 and all(len(row) == 2 for row in table.rows)


def test_csv_columns_and_comments_are_normalized_not_restructured() -> None:
    doc = ParsedDocument(
        file_type=FileType.CSV,
        blocks=(TableBlock(rows=(("1", "a"),), columns=("Name ", "Value")),),
        comments=("  Classification: INTERNAL ",),
    )
    cleaned = clean_document(doc).document
    table = cleaned.blocks[0]
    assert isinstance(table, TableBlock)
    assert table.columns == ("Name", "Value")
    assert cleaned.comments == ("Classification: INTERNAL",)


def test_warnings_from_parsing_are_carried_through_unchanged() -> None:
    assert clean_document(mixed_document()).document.warnings == (
        "nested table inside a cell was not extracted",
    )


def test_input_document_is_not_mutated() -> None:
    doc = banner_pdf()
    snapshot = copy.deepcopy(doc)
    clean_document(doc)
    assert doc == snapshot


def test_cleaning_returns_a_new_document_object() -> None:
    doc = mixed_document()
    assert clean_document(doc).document is not doc


def test_every_removal_is_reported_with_page_and_text() -> None:
    result = clean_document(banner_pdf())
    removed = [a for a in result.actions if a.kind.endswith("_removed")]
    assert removed
    assert all(a.page in (1, 2) and a.before for a in removed)
    assert {a.before for a in removed} >= {"AcmeBank | INTERNAL", "AcmeBank"}


def test_identical_final_lines_on_every_page_are_treated_as_footers() -> None:
    # Documented tradeoff: a line repeated at the bottom of every page is indistinguishable
    # from a running footer without layout data. The rule removes it and reports the removal.
    doc = ParsedDocument(
        file_type=FileType.PDF,
        blocks=(
            TextBlock(
                text="Intro one.\nBody alpha.\nBody beta.\nBody gamma.\nSee the rules.", page=1
            ),
            TextBlock(
                text="Intro two.\nBody delta.\nBody epsilon.\nBody zeta.\nSee the rules.", page=2
            ),
        ),
        page_count=2,
    )
    result = clean_document(doc)
    assert all("See the rules." not in b.text for b in result.document.blocks)  # type: ignore[union-attr]
    assert any(a.kind == "footer_removed" and a.before == "See the rules." for a in result.actions)


def test_empty_text_block_is_dropped_and_its_page_recorded_as_empty() -> None:
    doc = ParsedDocument(
        file_type=FileType.PDF,
        blocks=(TextBlock(text="Real content.", page=1), TextBlock(text="\u200b \x07", page=2)),
        page_count=2,
    )
    result = clean_document(doc)
    assert [b.page for b in result.document.blocks] == [1]  # type: ignore[union-attr]
    assert result.document.empty_pages == (2,)
    assert [a.kind for a in result.actions] == ["block_dropped"]


def test_document_with_nothing_left_after_cleaning_is_an_explicit_error() -> None:
    doc = ParsedDocument(file_type=FileType.TXT, blocks=(TextBlock(text="\x07\u200b"),))
    with pytest.raises(EmptyDocumentError, match="no content left after cleaning"):
        clean_document(doc)


def test_idempotent_on_a_cleaned_document() -> None:
    once = clean_document(banner_pdf())
    twice = clean_document(once.document)
    assert twice.document == once.document
    assert twice.actions == ()


def test_idempotent_on_mixed_content() -> None:
    once = clean_document(mixed_document())
    assert clean_document(once.document).document == once.document


# ---- real corpus --------------------------------------------------------------
FILES = sorted(CORPUS.glob("*/*/*")) if CORPUS.exists() else []
corpus = pytest.mark.skipif(not FILES, reason="synthetic corpus not present")


def _alnum(doc: ParsedDocument) -> int:
    total = 0
    for block in doc.blocks:
        if isinstance(block, TextBlock):
            total += sum(ch.isalnum() for ch in block.text)
        else:
            total += sum(ch.isalnum() for row in block.rows for cell in row for ch in cell)
    return total


@corpus
def test_every_corpus_document_cleans_without_error() -> None:
    for path in FILES:
        clean_document(parse_document(path.name, path.read_bytes()))


@corpus
def test_cleaning_is_idempotent_on_the_whole_corpus() -> None:
    for path in FILES:
        once = clean_document(parse_document(path.name, path.read_bytes()))
        twice = clean_document(once.document)
        assert twice.document == once.document, path.name
        assert twice.actions == (), path.name


@corpus
def test_no_letters_are_lost_beyond_the_removed_banner_lines() -> None:
    """Accounting: every letter/digit is either kept or belongs to a reported removal."""
    for path in FILES:
        original = parse_document(path.name, path.read_bytes())
        result = clean_document(original)
        removed_chars = sum(
            ch.isalnum() for a in result.actions if a.kind.endswith("_removed") for ch in a.before
        )
        assert _alnum(original) == _alnum(result.document) + removed_chars, path.name


@corpus
def test_corpus_banner_lines_are_removed_and_body_text_is_kept() -> None:
    doc = parse_document(
        "annual_budget_report_fy2026.pdf",
        (CORPUS / "acmebank/finance/annual_budget_report_fy2026.pdf").read_bytes(),
    )
    cleaned = clean_document(doc).document
    combined = "\n".join(b.text for b in cleaned.blocks if isinstance(b, TextBlock))  # type: ignore[union-attr]
    assert "ACB-FIN-BUD-026  |" not in combined
    assert "Capital Expenditure" in combined
    assert "AcmeBank" in combined  # the brand line on page 1 is a single occurrence: kept


@corpus
def test_corpus_table_header_split_across_pages_is_kept() -> None:
    path = CORPUS / "acmebank/it/system_architecture_core_banking_2026.pdf"
    cleaned = clean_document(parse_document(path.name, path.read_bytes())).document
    combined = "\n".join(b.text for b in cleaned.blocks if isinstance(b, TextBlock))  # type: ignore[union-attr]
    assert combined.count("Tier RTO RPO Availability target") == 2


@corpus
def test_corpus_hyphen_joins_are_only_in_messy_pdfs() -> None:
    joined_in = set()
    for path in FILES:
        result = clean_document(parse_document(path.name, path.read_bytes()))
        if any(a.kind == "hyphen_joined" for a in result.actions):
            joined_in.add(path.name)
    assert joined_in and all(name.endswith("_messy*.pdf") or "_messy" in name for name in joined_in)
    assert all(name.endswith(".pdf") for name in joined_in)
