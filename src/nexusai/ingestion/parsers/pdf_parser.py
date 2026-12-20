"""PDF text extraction, one block per page, 1-based page numbers. OCR is out of scope."""

import io

from pypdf import PasswordType, PdfReader

from nexusai.core.constants import FileType
from nexusai.ingestion.errors import (
    EmptyDocumentError,
    EncryptedDocumentError,
    MalformedDocumentError,
)
from nexusai.ingestion.models import ParsedDocument, TextBlock

_PDF_HEADER = b"%PDF-"
# The PDF spec allows junk before the header; readers accept it within the first 1024 bytes.
_HEADER_WINDOW = 1024


class PdfParser:
    file_type = FileType.PDF

    def parse(self, content: bytes) -> ParsedDocument:
        if _PDF_HEADER not in content[:_HEADER_WINDOW]:
            raise MalformedDocumentError("missing %PDF header")
        try:
            reader = PdfReader(io.BytesIO(content))
        except Exception as exc:  # pypdf raises several unrelated types for broken files
            raise MalformedDocumentError("cannot read PDF structure") from exc

        if reader.is_encrypted:
            # An empty user password is common and yields readable text. Anything else is refused.
            try:
                status = reader.decrypt("")
            except Exception as exc:
                raise EncryptedDocumentError("PDF is encrypted and cannot be decrypted") from exc
            if status == PasswordType.NOT_DECRYPTED:
                raise EncryptedDocumentError("PDF requires a password")

        try:
            pages = list(reader.pages)
        except Exception as exc:
            raise MalformedDocumentError("cannot enumerate PDF pages") from exc

        blocks: list[TextBlock] = []
        empty_pages: list[int] = []
        for number, page in enumerate(pages, start=1):
            try:
                text = page.extract_text() or ""
            except Exception as exc:
                raise MalformedDocumentError(f"cannot extract text from page {number}") from exc
            if text.strip():
                blocks.append(TextBlock(text=text, page=number))
            else:
                empty_pages.append(number)

        if not blocks:
            raise EmptyDocumentError("PDF has no extractable text (OCR is out of scope)")
        return ParsedDocument(
            file_type=self.file_type,
            blocks=tuple(blocks),
            page_count=len(pages),
            empty_pages=tuple(empty_pages),
        )
