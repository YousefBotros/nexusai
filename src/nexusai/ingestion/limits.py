"""Upload and archive limits, shared by the API (cheap checks) and the parsers (defense in depth).

What is checked where:
  * API, before storing: filename, extension, size, magic bytes, DOCX archive metadata.
  * Parser, before loading a DOCX: the same archive metadata checks.
  * Worker (Task 10): memory and time limits around parsing. Declared sizes in a zip header can
    be forged, so the archive checks here are advisory; the hard limits belong to the worker.
"""

import io
import posixpath
import re
import zipfile
from dataclasses import dataclass
from pathlib import PurePath
from typing import BinaryIO

from nexusai.core.constants import FileType
from nexusai.ingestion.errors import (
    ArchiveLimitError,
    InvalidFilenameError,
    MalformedDocumentError,
    UnsupportedFormatError,
)
from nexusai.ingestion.formats import EXTENSIONS

PDF_HEADER_WINDOW = 1024
DOCX_REQUIRED_PART = "word/document.xml"
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class UploadLimits:
    max_bytes: int = 25 * 1024 * 1024
    max_zip_entries: int = 2000
    max_zip_uncompressed_bytes: int = 200 * 1024 * 1024
    max_zip_ratio: int = 100


DEFAULT_LIMITS = UploadLimits()


def sanitize_filename(raw: str, *, max_length: int = 200) -> str:
    """Keep only a safe base name. Directory parts, control characters and leading dots are
    removed. The result is stored as metadata only; it never becomes a storage path."""
    base = raw.replace("\\", "/").split("/")[-1]
    base = _CONTROL_CHARS.sub("", base).strip().lstrip(".").rstrip(". ")
    if not base:
        raise InvalidFilenameError("filename is empty after sanitization")
    if len(base) > max_length:
        suffix = PurePath(base).suffix[:16]
        stem = base[: max_length - len(suffix)]
        base = stem + suffix
    return base


def file_type_for(filename: str) -> FileType:
    file_type = EXTENSIONS.get(PurePath(filename).suffix.lower())
    if file_type is None:
        raise UnsupportedFormatError(
            f"unsupported file extension {PurePath(filename).suffix.lower() or '(none)'!r}"
        )
    return file_type


def check_magic(file_type: FileType, head: bytes) -> None:
    """Cheap content check on the first bytes. Full validation happens in the worker."""
    if file_type is FileType.PDF:
        if b"%PDF-" not in head[:PDF_HEADER_WINDOW]:
            raise MalformedDocumentError("content does not match a PDF")
    elif file_type is FileType.DOCX:
        if not head.startswith(b"PK\x03\x04"):
            raise MalformedDocumentError("content does not match a DOCX package")
    else:  # TXT and CSV are text: binary content is refused, encoding is checked by the worker
        if b"\x00" in head:
            raise MalformedDocumentError("content looks binary, not text")


def inspect_docx_archive(source: BinaryIO, limits: UploadLimits = DEFAULT_LIMITS) -> None:
    """Check zip structure and declared sizes without extracting anything."""
    try:
        archive = zipfile.ZipFile(source)
    except zipfile.BadZipFile as exc:
        raise MalformedDocumentError("content does not match a DOCX package") from exc
    with archive:
        infos = archive.infolist()
        if len(infos) > limits.max_zip_entries:
            raise ArchiveLimitError(f"archive has more than {limits.max_zip_entries} entries")
        total = 0
        for info in infos:
            name = info.filename
            if posixpath.isabs(name) or ".." in PurePath(name).parts:
                raise ArchiveLimitError("archive contains an unsafe entry name")
            total += info.file_size
            if total > limits.max_zip_uncompressed_bytes:
                raise ArchiveLimitError("archive exceeds the uncompressed size limit")
            if info.file_size and info.compress_size == 0:
                raise ArchiveLimitError("archive entry has an impossible compression ratio")
            if info.compress_size and info.file_size / info.compress_size > limits.max_zip_ratio:
                raise ArchiveLimitError("archive entry exceeds the compression ratio limit")
        if DOCX_REQUIRED_PART not in archive.namelist():
            raise MalformedDocumentError("content does not match a DOCX package")


def inspect_docx_bytes(content: bytes, limits: UploadLimits = DEFAULT_LIMITS) -> None:
    inspect_docx_archive(io.BytesIO(content), limits)
