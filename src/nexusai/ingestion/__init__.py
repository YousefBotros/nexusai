"""Document ingestion. Task 3 provides parsing only: bytes in, ParsedDocument out."""

from nexusai.ingestion.base import DocumentParser
from nexusai.ingestion.errors import (
    ArchiveLimitError,
    DecodingError,
    EmptyDocumentError,
    EncryptedDocumentError,
    FileTooLargeError,
    InvalidFilenameError,
    MalformedDocumentError,
    ParseError,
    UnsupportedFormatError,
)
from nexusai.ingestion.models import Block, ParsedDocument, TableBlock, TextBlock
from nexusai.ingestion.registry import ParserRegistry, default_registry, parse_document

__all__ = [
    "ArchiveLimitError",
    "Block",
    "DecodingError",
    "DocumentParser",
    "EmptyDocumentError",
    "EncryptedDocumentError",
    "FileTooLargeError",
    "InvalidFilenameError",
    "MalformedDocumentError",
    "ParseError",
    "ParsedDocument",
    "ParserRegistry",
    "TableBlock",
    "TextBlock",
    "UnsupportedFormatError",
    "default_registry",
    "parse_document",
]
