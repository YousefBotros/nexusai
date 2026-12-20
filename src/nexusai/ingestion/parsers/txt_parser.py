from nexusai.core.constants import FileType
from nexusai.ingestion.errors import EmptyDocumentError
from nexusai.ingestion.models import ParsedDocument, TextBlock
from nexusai.ingestion.text import decode_text


class TxtParser:
    file_type = FileType.TXT

    def parse(self, content: bytes) -> ParsedDocument:
        decoded = decode_text(content)
        if not decoded.text.strip():
            raise EmptyDocumentError("text file contains no content")
        warnings = (
            (f"decoded with fallback encoding {decoded.encoding}",) if decoded.fallback_used else ()
        )
        return ParsedDocument(
            file_type=self.file_type,
            blocks=(TextBlock(text=decoded.text),),
            encoding=decoded.encoding,
            warnings=warnings,
        )
