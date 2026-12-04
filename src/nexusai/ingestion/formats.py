"""Supported formats by extension. Kept apart from the registry to avoid an import cycle."""

from pathlib import PurePath

from nexusai.core.constants import FileType

EXTENSIONS: dict[str, FileType] = {
    ".pdf": FileType.PDF,
    ".docx": FileType.DOCX,
    ".txt": FileType.TXT,
    ".csv": FileType.CSV,
}


def file_type_of(filename: str) -> FileType | None:
    return EXTENSIONS.get(PurePath(filename).suffix.lower())
