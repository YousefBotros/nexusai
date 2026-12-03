"""Dispatch a file to the parser for its extension. The only place that knows the mapping."""

from collections.abc import Iterable
from pathlib import PurePath

from nexusai.core.constants import FileType
from nexusai.ingestion.base import DocumentParser
from nexusai.ingestion.errors import ParseError, UnsupportedFormatError
from nexusai.ingestion.models import ParsedDocument
from nexusai.ingestion.parsers import CsvParser, DocxParser, PdfParser, TxtParser

EXTENSIONS: dict[str, FileType] = {
    ".pdf": FileType.PDF,
    ".docx": FileType.DOCX,
    ".txt": FileType.TXT,
    ".csv": FileType.CSV,
}


class ParserRegistry:
    def __init__(self, parsers: Iterable[DocumentParser]) -> None:
        self._parsers: dict[FileType, DocumentParser] = {p.file_type: p for p in parsers}

    def parser_for(self, filename: str) -> DocumentParser:
        suffix = PurePath(filename).suffix.lower()
        file_type = EXTENSIONS.get(suffix)
        if file_type is None or file_type not in self._parsers:
            raise UnsupportedFormatError(f"unsupported file extension {suffix or '(none)'!r}")
        return self._parsers[file_type]

    def parse(self, filename: str, content: bytes) -> ParsedDocument:
        parser = self.parser_for(filename)
        try:
            return parser.parse(content)
        except ParseError as exc:
            exc.filename = filename
            raise


def default_registry() -> ParserRegistry:
    return ParserRegistry([PdfParser(), DocxParser(), TxtParser(), CsvParser()])


def parse_document(filename: str, content: bytes) -> ParsedDocument:
    return default_registry().parse(filename, content)
