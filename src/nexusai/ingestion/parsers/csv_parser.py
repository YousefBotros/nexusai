"""CSV: leading '#' lines are metadata; everything after them is a header row plus data rows."""

import csv
import io

from nexusai.core.constants import FileType
from nexusai.ingestion.errors import EmptyDocumentError, MalformedDocumentError
from nexusai.ingestion.models import ParsedDocument, TableBlock
from nexusai.ingestion.text import decode_text


class CsvParser:
    file_type = FileType.CSV

    def parse(self, content: bytes) -> ParsedDocument:
        decoded = decode_text(content)
        # keepends=True so that rejoining the body later reproduces the text exactly.
        lines = decoded.text.splitlines(keepends=True)

        comments: list[str] = []
        index = 0
        while index < len(lines) and lines[index].startswith("#"):
            comments.append(lines[index].rstrip("\r\n")[1:].strip())
            index += 1

        body = "".join(lines[index:])
        try:
            rows = [tuple(row) for row in csv.reader(io.StringIO(body, newline=""))]
        except csv.Error as exc:
            raise MalformedDocumentError(f"CSV structure is invalid: {exc}") from exc
        rows = [row for row in rows if row]  # blank lines are not records

        if not rows:
            raise EmptyDocumentError("CSV contains no header or rows")
        header, data = rows[0], rows[1:]
        if not data:
            raise EmptyDocumentError("CSV has a header but no data rows")

        warnings: list[str] = []
        for number, row in enumerate(data, start=2):  # line 1 is the header
            if len(row) != len(header):
                warnings.append(f"row {number} has {len(row)} values; header has {len(header)}")
            if row and row[0].startswith("#"):
                warnings.append(f"row {number} starts with '#' and was kept as data")

        return ParsedDocument(
            file_type=self.file_type,
            blocks=(TableBlock(columns=header, rows=tuple(data)),),
            comments=tuple(comments),
            encoding=decoded.encoding,
            warnings=tuple(warnings)
            + (
                (f"decoded with fallback encoding {decoded.encoding}",)
                if decoded.fallback_used
                else ()
            ),
        )
