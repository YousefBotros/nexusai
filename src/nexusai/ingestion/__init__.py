"""Document ingestion. Task 3 provides parsing only: bytes in, ParsedDocument out."""

from nexusai.ingestion.base import DocumentParser
from nexusai.ingestion.errors import (
    DecodingError,
    EmptyDocumentError,
    EncryptedDocumentError,
    MalformedDocumentError,
    ParseError,
    UnsupportedFormatError,
)
from nexusai.ingestion.models import Block, ParsedDocument, TableBlock, TextBlock
from nexusai.ingestion.registry import ParserRegistry, default_registry, parse_document

__all__ = [
    "Block",
    "DecodingError",
    "DocumentParser",
    "EmptyDocumentError",
    "EncryptedDocumentError",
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
