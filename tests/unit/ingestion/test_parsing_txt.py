import codecs

import pytest

from nexusai.ingestion import DecodingError, EmptyDocumentError, TextBlock
from nexusai.ingestion.parsers import TxtParser


def parse(content: bytes):  # type: ignore[no-untyped-def]
    return TxtParser().parse(content)


def test_plain_utf8_is_extracted_exactly() -> None:
    doc = parse(b"Policy: 500 EUR\nLine two")
    assert doc.blocks == (TextBlock(text="Policy: 500 EUR\nLine two"),)
    assert doc.encoding == "utf-8"
    assert doc.warnings == ()


def test_utf8_non_ascii_characters_survive() -> None:
    text = "Café résumé — München 中文 €"
    doc = parse(text.encode("utf-8"))
    assert doc.blocks[0].text == text  # type: ignore[union-attr]


def test_utf8_bom_is_stripped_and_reported() -> None:
    doc = parse(codecs.BOM_UTF8 + b"Header line")
    assert doc.blocks[0].text == "Header line"  # type: ignore[union-attr]
    assert doc.encoding == "utf-8-bom"


def test_utf16_with_bom_is_supported() -> None:
    doc = parse("Hello UTF-16".encode("utf-16"))
    assert doc.blocks[0].text == "Hello UTF-16"  # type: ignore[union-attr]
    assert doc.encoding == "utf-16"


def test_cp1252_fallback_is_used_and_reported_as_a_warning() -> None:
    doc = parse("Caf\xe9 au lait".encode("cp1252"))
    assert doc.blocks[0].text == "Café au lait"  # type: ignore[union-attr]
    assert doc.encoding == "cp1252"
    assert any("fallback encoding cp1252" in w for w in doc.warnings)


def test_undecodable_bytes_raise_a_clear_decoding_error() -> None:
    # 0x81 is undefined in cp1252 and invalid in UTF-8.
    with pytest.raises(DecodingError, match="not valid cp1252"):
        parse(b"prefix \x81 suffix")


def test_binary_content_with_nul_bytes_is_rejected() -> None:
    with pytest.raises(DecodingError, match="binary"):
        parse(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")


def test_whitespace_only_file_is_an_empty_document() -> None:
    with pytest.raises(EmptyDocumentError):
        parse(b"  \n\t\n")


def test_empty_file_is_an_empty_document() -> None:
    with pytest.raises(EmptyDocumentError):
        parse(b"")
