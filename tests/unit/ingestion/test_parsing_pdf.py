import pytest
from tests.unit.ingestion.builders import make_encrypted_pdf, make_pdf

from nexusai.ingestion import (
    EmptyDocumentError,
    EncryptedDocumentError,
    MalformedDocumentError,
    ParsedDocument,
    TextBlock,
)
from nexusai.ingestion.parsers import PdfParser


def parse(content: bytes) -> ParsedDocument:
    return PdfParser().parse(content)


def test_single_page_extracts_text_with_page_number_one() -> None:
    doc = parse(make_pdf(["Expense limit is 500 EUR"]))
    assert doc.page_count == 1
    assert doc.empty_pages == ()
    assert len(doc.blocks) == 1
    block = doc.blocks[0]
    assert isinstance(block, TextBlock)
    assert block.page == 1
    assert "Expense limit is 500 EUR" in block.text


def test_multi_page_keeps_one_based_page_numbers_in_order() -> None:
    doc = parse(make_pdf(["Alpha section", "Beta section", "Gamma section"]))
    assert doc.page_count == 3
    assert [b.page for b in doc.blocks if isinstance(b, TextBlock)] == [1, 2, 3]
    assert "Beta section" in doc.blocks[1].text  # type: ignore[union-attr]


def test_empty_pages_produce_no_block_but_are_recorded() -> None:
    doc = parse(make_pdf(["First", "", "Third", ""]))
    assert doc.page_count == 4
    assert doc.empty_pages == (2, 4)
    assert [b.page for b in doc.blocks if isinstance(b, TextBlock)] == [1, 3]


def test_multi_line_page_text_is_kept_inside_one_block() -> None:
    doc = parse(make_pdf(["Line one\nLine two\nLine three"]))
    text = doc.blocks[0].text  # type: ignore[union-attr]
    for line in ("Line one", "Line two", "Line three"):
        assert line in text


def test_all_pages_empty_is_an_explicit_empty_document_error() -> None:
    with pytest.raises(EmptyDocumentError, match="no extractable text"):
        parse(make_pdf(["", ""]))


def test_zero_length_input_is_malformed() -> None:
    with pytest.raises(MalformedDocumentError, match="missing %PDF header"):
        parse(b"")


def test_non_pdf_content_is_malformed() -> None:
    with pytest.raises(MalformedDocumentError, match="missing %PDF header"):
        parse(b"this is a text file named like a pdf")


def test_truncated_pdf_is_malformed() -> None:
    truncated = make_pdf(["abc"])[:-60]
    with pytest.raises(MalformedDocumentError):
        parse(truncated)


def test_pdf_requiring_a_user_password_is_refused() -> None:
    with pytest.raises(EncryptedDocumentError, match="requires a password"):
        parse(make_encrypted_pdf(user_password="secret"))


def test_owner_only_encryption_with_empty_user_password_is_readable() -> None:
    doc = parse(make_encrypted_pdf(user_password="", owner_password="owner-secret"))
    assert "Confidential figure" in doc.blocks[0].text  # type: ignore[union-attr]


def test_error_codes_are_stable_for_api_mapping() -> None:
    assert EncryptedDocumentError.code == "encrypted_document"
    assert MalformedDocumentError.code == "malformed_document"
    assert EmptyDocumentError.code == "empty_document"
