import io
import zipfile

import pytest
from tests.unit.ingestion.builders import make_docx, make_pdf

from nexusai.core.constants import FileType
from nexusai.ingestion import (
    ArchiveLimitError,
    InvalidFilenameError,
    MalformedDocumentError,
    UnsupportedFormatError,
    parse_document,
)
from nexusai.ingestion.limits import (
    UploadLimits,
    check_magic,
    file_type_for,
    inspect_docx_bytes,
    sanitize_filename,
)
from nexusai.ingestion.parsers import DocxParser


def zip_of(entries: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def bomb() -> bytes:
    """A DOCX-shaped archive whose one part is 20 MB of zeros: a very high compression ratio."""
    return zip_of({"word/document.xml": b"\x00" * (20 * 1024 * 1024)})


# ---- filenames ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../../etc/passwd.pdf", "passwd.pdf"),
        ("C:\\Users\\admin\\policy.pdf", "policy.pdf"),
        ("/abs/path/report.docx", "report.docx"),
        (".hidden.pdf", "hidden.pdf"),
        ("bad\x00name\x1f.txt", "badname.txt"),
        ("trailing dots...pdf", "trailing dots...pdf"),
        ("  spaced.csv  ", "spaced.csv"),
    ],
)
def test_filenames_are_reduced_to_a_safe_base_name(raw: str, expected: str) -> None:
    assert sanitize_filename(raw) == expected


def test_overlong_filename_keeps_its_extension() -> None:
    result = sanitize_filename("x" * 500 + ".pdf", max_length=50)
    assert len(result) == 50 and result.endswith(".pdf")


@pytest.mark.parametrize("raw", ["", "   ", "...", "/", "\x00\x01"])
def test_filenames_empty_after_sanitization_are_refused(raw: str) -> None:
    with pytest.raises(InvalidFilenameError):
        sanitize_filename(raw)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("POLICY.PDF", FileType.PDF),
        ("a.docx", FileType.DOCX),
        ("b.TXT", FileType.TXT),
        ("c.csv", FileType.CSV),
    ],
)
def test_supported_extensions_map_case_insensitively(name: str, expected: FileType) -> None:
    assert file_type_for(name) is expected


@pytest.mark.parametrize("name", ["legacy.doc", "sheet.xlsx", "noext", "x.pdf.exe"])
def test_unsupported_extensions_are_refused(name: str) -> None:
    with pytest.raises(UnsupportedFormatError):
        file_type_for(name)


# ---- magic bytes --------------------------------------------------------------
def test_magic_accepts_matching_content() -> None:
    check_magic(FileType.PDF, make_pdf(["x"])[:64])
    check_magic(FileType.DOCX, make_docx(["x"])[:64])
    check_magic(FileType.TXT, b"plain")
    check_magic(FileType.CSV, b"a,b\n1,2\n")


@pytest.mark.parametrize(
    ("file_type", "head"),
    [
        (FileType.PDF, b"just text"),
        (FileType.DOCX, b"%PDF-1.4 not a zip"),
        (FileType.TXT, b"abc\x00def"),
        (FileType.CSV, b"\x00\x01binary"),
    ],
)
def test_magic_refuses_mismatched_content(file_type: FileType, head: bytes) -> None:
    with pytest.raises(MalformedDocumentError):
        check_magic(file_type, head)


# ---- DOCX archive limits ------------------------------------------------------
def test_ordinary_docx_passes_the_archive_checks() -> None:
    inspect_docx_bytes(make_docx(["Hello", [["a", "b"]]]))


def test_zip_bomb_is_refused_before_parsing() -> None:
    with pytest.raises(ArchiveLimitError, match="compression ratio"):
        inspect_docx_bytes(bomb())
    with pytest.raises(ArchiveLimitError):
        DocxParser().parse(bomb())


def test_too_many_entries_are_refused() -> None:
    entries = {f"part{i}.xml": b"x" for i in range(10)} | {"word/document.xml": b"x"}
    with pytest.raises(ArchiveLimitError, match="entries"):
        inspect_docx_bytes(zip_of(entries), UploadLimits(max_zip_entries=5))


def test_total_uncompressed_size_limit_is_enforced() -> None:
    entries = {"word/document.xml": b"a" * 5000, "other.xml": b"b" * 5000}
    with pytest.raises(ArchiveLimitError, match="uncompressed size"):
        inspect_docx_bytes(
            zip_of(entries, zipfile.ZIP_STORED), UploadLimits(max_zip_uncompressed_bytes=8000)
        )


def test_path_traversal_entry_names_are_refused() -> None:
    entries = {"word/document.xml": b"x", "../../evil.xml": b"x"}
    with pytest.raises(ArchiveLimitError, match="unsafe entry name"):
        inspect_docx_bytes(zip_of(entries, zipfile.ZIP_STORED))


def test_zip_without_the_document_part_is_malformed() -> None:
    with pytest.raises(MalformedDocumentError, match="does not match a DOCX"):
        inspect_docx_bytes(zip_of({"readme.txt": b"hi"}, zipfile.ZIP_STORED))


def test_non_zip_bytes_are_malformed_not_a_crash() -> None:
    with pytest.raises(MalformedDocumentError):
        inspect_docx_bytes(b"not a zip at all")


def test_registry_path_still_refuses_bombs_with_the_archive_code() -> None:
    with pytest.raises(ArchiveLimitError) as info:
        parse_document("bomb.docx", bomb())
    assert info.value.code == "archive_limit_exceeded"
    assert info.value.filename == "bomb.docx"
