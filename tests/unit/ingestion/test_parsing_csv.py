import pytest

from nexusai.ingestion import EmptyDocumentError, ParsedDocument, TableBlock
from nexusai.ingestion.parsers import CsvParser


def parse(content: bytes) -> ParsedDocument:
    return CsvParser().parse(content)


SAMPLE = (
    b"# Classification: INTERNAL\n"
    b"# Document ID: ACB-FIN-HBK-003\n"
    b"# Note: sample data\n"
    b"Category,Limit,Currency\n"
    b"Meals,50,EUR\n"
    b"Travel,120,EUR\n"
)


def test_headers_and_rows_are_preserved() -> None:
    doc = parse(SAMPLE)
    table = doc.blocks[0]
    assert isinstance(table, TableBlock)
    assert table.columns == ("Category", "Limit", "Currency")
    assert table.rows == (("Meals", "50", "EUR"), ("Travel", "120", "EUR"))


def test_leading_comment_lines_are_metadata_not_rows() -> None:
    doc = parse(SAMPLE)
    assert doc.comments == (
        "Classification: INTERNAL",
        "Document ID: ACB-FIN-HBK-003",
        "Note: sample data",
    )
    table = doc.blocks[0]
    assert isinstance(table, TableBlock)
    assert all(not row[0].startswith("#") for row in table.rows)
    assert len(table.rows) == 2


def test_no_preamble_means_no_comments() -> None:
    assert parse(b"a,b\n1,2\n").comments == ()


def test_quoted_fields_keep_commas_and_embedded_newlines() -> None:
    doc = parse(b'name,note\n"Smith, J","line one\nline two"\n')
    table = doc.blocks[0]
    assert isinstance(table, TableBlock)
    assert table.rows == (("Smith, J", "line one\nline two"),)


def test_empty_cells_are_kept_as_empty_strings() -> None:
    doc = parse(b"a,b,c\n1,,3\n")
    assert doc.blocks[0].rows == (("1", "", "3"),)  # type: ignore[union-attr]


def test_blank_lines_are_not_records() -> None:
    doc = parse(b"a,b\n1,2\n\n3,4\n")
    assert doc.blocks[0].rows == (("1", "2"), ("3", "4"))  # type: ignore[union-attr]


def test_ragged_rows_are_kept_and_reported() -> None:
    doc = parse(b"a,b,c\n1,2,3\n4,5\n")
    assert doc.blocks[0].rows == (("1", "2", "3"), ("4", "5"))  # type: ignore[union-attr]
    assert any("row 3 has 2 values; header has 3" in w for w in doc.warnings)


def test_hash_row_after_header_is_kept_as_data_with_warning() -> None:
    doc = parse(b"a,b\n# not a comment,x\n")
    assert doc.comments == ()
    assert doc.blocks[0].rows == (("# not a comment", "x"),)  # type: ignore[union-attr]
    assert any("starts with '#'" in w for w in doc.warnings)


def test_header_only_is_an_empty_document() -> None:
    with pytest.raises(EmptyDocumentError, match="no data rows"):
        parse(b"a,b,c\n")


def test_comment_only_is_an_empty_document() -> None:
    with pytest.raises(EmptyDocumentError):
        parse(b"# just a comment\n# another\n")


def test_empty_file_is_an_empty_document() -> None:
    with pytest.raises(EmptyDocumentError):
        parse(b"")


def test_utf8_bom_in_csv_is_removed_before_headers_are_read() -> None:
    doc = parse(b"\xef\xbb\xbf# note\nname,value\nx,1\n")
    assert doc.blocks[0].columns == ("name", "value")  # type: ignore[union-attr]
    assert doc.comments == ("note",)


def test_field_larger_than_the_csv_limit_is_malformed() -> None:
    from nexusai.ingestion import MalformedDocumentError

    oversized = b"a,b\n" + b"x" * (200 * 1024) + b",1\n"
    with pytest.raises(MalformedDocumentError, match="CSV structure is invalid"):
        parse(oversized)


def test_cp1252_csv_is_decoded_with_a_fallback_warning() -> None:
    doc = parse("name,city\nJosé,Zürich\n".encode("cp1252"))
    assert doc.blocks[0].rows == (("José", "Zürich"),)  # type: ignore[union-attr]
    assert doc.encoding == "cp1252"
    assert any("fallback encoding cp1252" in w for w in doc.warnings)
