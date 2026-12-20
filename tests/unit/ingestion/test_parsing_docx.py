import io

import pytest
from docx import Document as read_docx
from tests.unit.ingestion.builders import make_docx

from nexusai.ingestion import (
    EmptyDocumentError,
    MalformedDocumentError,
    ParsedDocument,
    TableBlock,
    TextBlock,
)
from nexusai.ingestion.parsers import DocxParser


def parse(content: bytes) -> ParsedDocument:
    return DocxParser().parse(content)


def test_paragraphs_are_extracted_in_order_and_empty_ones_skipped() -> None:
    doc = parse(make_docx(["First paragraph", "", "   ", "Second paragraph"]))
    texts = [b.text for b in doc.blocks if isinstance(b, TextBlock)]
    assert texts == ["First paragraph", "Second paragraph"]


def test_table_cells_are_preserved_as_a_grid() -> None:
    doc = parse(make_docx([[["Document ID", "ACB-FIN-POL-011"], ["Owner", "Finance"]]]))
    table = doc.blocks[0]
    assert isinstance(table, TableBlock)
    assert table.rows == (("Document ID", "ACB-FIN-POL-011"), ("Owner", "Finance"))
    assert table.columns is None  # DOCX headers are not inferred


def test_table_rows_and_columns_are_not_flattened_into_text() -> None:
    doc = parse(
        make_docx(
            [[["Limit", "Meals", "Travel"], ["Daily", "50", "120"], ["Monthly", "900", "2400"]]]
        )
    )
    table = doc.blocks[0]
    assert isinstance(table, TableBlock)
    assert len(table.rows) == 3
    assert all(len(row) == 3 for row in table.rows)
    assert table.rows[2] == ("Monthly", "900", "2400")


def test_document_order_is_paragraph_table_paragraph() -> None:
    doc = parse(make_docx(["Before", [["a", "b"]], "After"]))
    kinds = [type(b) for b in doc.blocks]
    assert kinds == [TextBlock, TableBlock, TextBlock]
    assert doc.blocks[0].text == "Before"  # type: ignore[union-attr]
    assert doc.blocks[2].text == "After"  # type: ignore[union-attr]


def test_table_between_two_tables_keeps_both_in_order() -> None:
    doc = parse(make_docx([[["t1"]], "middle", [["t2"]]]))
    assert [type(b) for b in doc.blocks] == [TableBlock, TextBlock, TableBlock]
    assert doc.blocks[0].rows == (("t1",),)  # type: ignore[union-attr]
    assert doc.blocks[2].rows == (("t2",),)  # type: ignore[union-attr]


def test_nested_table_is_reported_not_silently_dropped() -> None:
    buffer = io.BytesIO()
    document = read_docx()
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "outer"
    table.cell(0, 0).add_table(rows=1, cols=1).cell(0, 0).text = "inner"
    document.save(buffer)
    doc = parse(buffer.getvalue())
    assert any("nested table" in w for w in doc.warnings)
    # Word requires a paragraph after a nested table, so the cell holds "outer" plus an empty
    # paragraph. The parser keeps paragraphs faithfully; trimming belongs to cleaning.
    assert doc.blocks[0].rows == (("outer\n",),)  # type: ignore[union-attr]


def test_multi_paragraph_cell_joins_paragraphs_with_newlines() -> None:
    buffer = io.BytesIO()
    document = read_docx()
    cell = document.add_table(rows=1, cols=1).cell(0, 0)
    cell.text = "line one"
    cell.add_paragraph("line two")
    document.save(buffer)
    doc = parse(buffer.getvalue())
    assert doc.blocks[0].rows == (("line one\nline two",),)  # type: ignore[union-attr]


def test_empty_document_is_an_explicit_error() -> None:
    with pytest.raises(EmptyDocumentError):
        parse(make_docx(["", "  "]))


def test_non_zip_content_is_malformed() -> None:
    with pytest.raises(MalformedDocumentError, match="not a DOCX package"):
        parse(b"plain text pretending to be a word document")


def test_zip_without_word_package_is_malformed() -> None:
    buffer = io.BytesIO()
    import zipfile

    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("readme.txt", "not a docx")
    # Archive checks run before loading, so the message names the missing part.
    with pytest.raises(MalformedDocumentError, match="content does not match a DOCX package"):
        parse(buffer.getvalue())


def _with_body_xml(xml_fragment: str) -> bytes:
    """Insert raw body-level XML before sectPr, the way Word stores it."""
    from docx.oxml import parse_xml
    from docx.oxml.ns import qn

    document = read_docx()
    document.add_paragraph("before")
    body = document.element.body
    sect = body.find(qn("w:sectPr"))
    fragment = parse_xml(
        f'<w:root xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"{xml_fragment}</w:root>"
    )
    for child in list(fragment):
        if sect is not None:
            sect.addprevious(child)
        else:
            body.append(child)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_content_control_text_is_extracted_in_position() -> None:
    xml = (
        "<w:sdt><w:sdtContent><w:p><w:r><w:t>inside control</w:t></w:r></w:p>"
        "</w:sdtContent></w:sdt>"
    )
    doc = parse(_with_body_xml(xml))
    assert [b.text for b in doc.blocks if isinstance(b, TextBlock)] == ["before", "inside control"]
    assert doc.warnings == ()


def test_unsupported_body_element_is_reported_not_silently_dropped() -> None:
    doc = parse(_with_body_xml('<w:customXml w:uri="urn:example"/>'))
    assert any("skipped unsupported body element customXml" in w for w in doc.warnings)
    assert doc.blocks[0].text == "before"  # type: ignore[union-attr]
