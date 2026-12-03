import pytest
from tests.unit.ingestion.builders import make_docx, make_pdf

from nexusai.core.constants import FileType
from nexusai.ingestion import (
    MalformedDocumentError,
    ParseError,
    UnsupportedFormatError,
    default_registry,
    parse_document,
)
from nexusai.ingestion.parsers import CsvParser, DocxParser, PdfParser, TxtParser


@pytest.mark.parametrize(
    ("filename", "expected_type"),
    [
        ("policy.pdf", FileType.PDF),
        ("policy.docx", FileType.DOCX),
        ("notes.txt", FileType.TXT),
        ("limits.csv", FileType.CSV),
        ("POLICY.PDF", FileType.PDF),  # extension matching is case-insensitive
        ("nested/dir/Limits.Csv", FileType.CSV),
    ],
)
def test_registry_selects_the_parser_for_each_extension(
    filename: str, expected_type: FileType
) -> None:
    parser = default_registry().parser_for(filename)
    assert parser.file_type is expected_type


def test_registry_maps_to_the_expected_parser_classes() -> None:
    registry = default_registry()
    assert isinstance(registry.parser_for("a.pdf"), PdfParser)
    assert isinstance(registry.parser_for("a.docx"), DocxParser)
    assert isinstance(registry.parser_for("a.txt"), TxtParser)
    assert isinstance(registry.parser_for("a.csv"), CsvParser)


@pytest.mark.parametrize(
    "filename", ["legacy.doc", "sheet.xlsx", "README", "archive.zip", "x.PDF.exe"]
)
def test_unsupported_extensions_are_refused_explicitly(filename: str) -> None:
    with pytest.raises(UnsupportedFormatError) as info:
        default_registry().parser_for(filename)
    assert info.value.code == "unsupported_format"


def test_parse_document_dispatches_and_returns_the_right_type() -> None:
    assert parse_document("p.pdf", make_pdf(["hi"])).file_type is FileType.PDF
    assert parse_document("d.docx", make_docx(["hi"])).file_type is FileType.DOCX
    assert parse_document("t.txt", b"hi").file_type is FileType.TXT
    assert parse_document("c.csv", b"a\n1\n").file_type is FileType.CSV


def test_error_carries_the_filename_for_reporting() -> None:
    with pytest.raises(ParseError) as info:
        parse_document("broken.pdf", b"not a pdf")
    assert info.value.filename == "broken.pdf"
    assert isinstance(info.value, MalformedDocumentError)


def test_content_that_does_not_match_its_extension_is_malformed() -> None:
    # A text file renamed to .pdf must fail as malformed, not parse as text.
    with pytest.raises(MalformedDocumentError):
        parse_document("renamed.pdf", b"just text, not a pdf")


def test_unsupported_format_error_message_does_not_echo_file_content() -> None:
    with pytest.raises(UnsupportedFormatError) as info:
        parse_document("secret-name.bin", b"TOP SECRET CONTENT")
    assert "TOP SECRET" not in info.value.message
