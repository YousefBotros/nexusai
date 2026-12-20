"""DOCX extraction in document order: paragraphs as TextBlocks, tables as TableBlocks.

Cell text keeps paragraphs inside a cell joined with newlines. Merged cells are read once per
<w:tc>, so the grid stays faithful and nothing is duplicated. Content the parser does not
handle (nested tables, unknown body elements) is named in `warnings`, never dropped silently.
"""

import io
from collections.abc import Iterator
from typing import Any

from docx import Document as load_document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from nexusai.core.constants import FileType
from nexusai.ingestion.errors import EmptyDocumentError, MalformedDocumentError
from nexusai.ingestion.limits import DEFAULT_LIMITS, UploadLimits, inspect_docx_bytes
from nexusai.ingestion.models import Block, ParsedDocument, TableBlock, TextBlock

_ZIP_MAGIC = b"PK\x03\x04"
# Body-level elements that carry no reader-visible content.
_IGNORED = frozenset({qn("w:sectPr"), qn("w:bookmarkStart"), qn("w:bookmarkEnd")})


class DocxParser:
    file_type = FileType.DOCX

    def __init__(self, limits: UploadLimits = DEFAULT_LIMITS) -> None:
        self._limits = limits

    def parse(self, content: bytes) -> ParsedDocument:
        if not content.startswith(_ZIP_MAGIC):
            raise MalformedDocumentError("not a DOCX package (missing zip container)")
        inspect_docx_bytes(content, self._limits)  # archive limits before any content is read
        try:
            document = load_document(io.BytesIO(content))
        except Exception as exc:
            raise MalformedDocumentError("cannot read DOCX package") from exc

        warnings: list[str] = []
        blocks: list[Block] = []
        for element in _body_elements(document.element.body, warnings):
            if element.tag == qn("w:p"):
                text = Paragraph(element, document).text
                if text.strip():
                    blocks.append(TextBlock(text=text))
            elif element.tag == qn("w:tbl"):
                rows = _table_rows(element, document, warnings)
                if any(cell for row in rows for cell in row):
                    blocks.append(TableBlock(rows=rows))
                else:
                    warnings.append("empty table skipped")

        if not blocks:
            raise EmptyDocumentError("DOCX contains no text or table content")
        return ParsedDocument(
            file_type=self.file_type, blocks=tuple(blocks), warnings=tuple(warnings)
        )


def _body_elements(parent: Any, warnings: list[str]) -> Iterator[Any]:
    """Paragraphs and tables in order, descending into content controls (w:sdt)."""
    for child in parent.iterchildren():
        if child.tag in _IGNORED:
            continue
        if child.tag == qn("w:sdt"):
            content = child.find(qn("w:sdtContent"))
            if content is not None:
                yield from _body_elements(content, warnings)
            continue
        if child.tag in (qn("w:p"), qn("w:tbl")):
            yield child
            continue
        warnings.append(f"skipped unsupported body element {child.tag.rsplit('}', 1)[-1]}")


def _table_rows(table: Any, document: Any, warnings: list[str]) -> tuple[tuple[str, ...], ...]:
    rows: list[tuple[str, ...]] = []
    for tr in table.iterchildren(qn("w:tr")):
        cells: list[str] = []
        for tc in tr.iterchildren(qn("w:tc")):
            if tc.find(qn("w:tbl")) is not None:
                warnings.append("nested table inside a cell was not extracted")
            cells.append("\n".join(Paragraph(p, document).text for p in tc.iterchildren(qn("w:p"))))
        rows.append(tuple(cells))
    return tuple(rows)
