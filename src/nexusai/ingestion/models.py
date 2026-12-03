"""Common parsed-document representation shared by all parsers.

Design rules:
  * Immutable (frozen dataclasses), so later stages cannot mutate what was parsed.
  * `blocks` is in document order. Parsers never reorder content.
  * Nothing is silently dropped: anything skipped on purpose is named in `warnings`.
"""

from dataclasses import dataclass

from nexusai.core.constants import FileType


@dataclass(frozen=True)
class TextBlock:
    text: str
    page: int | None = None  # 1-based; PDF only


@dataclass(frozen=True)
class TableBlock:
    """A grid of cells. `columns` is set only when the format declares headers (CSV).

    DOCX tables are kept as a grid with `columns=None`: a first row is often a key/value
    pair rather than a header, so the parser does not guess (see the Task 3 report).
    """

    rows: tuple[tuple[str, ...], ...]
    columns: tuple[str, ...] | None = None
    page: int | None = None


Block = TextBlock | TableBlock


@dataclass(frozen=True)
class ParsedDocument:
    file_type: FileType
    blocks: tuple[Block, ...]
    page_count: int | None = None  # PDF only
    empty_pages: tuple[int, ...] = ()  # PDF pages with no extractable text, 1-based
    comments: tuple[str, ...] = ()  # CSV leading '#' preamble, without the '#'
    encoding: str | None = None  # TXT/CSV: the encoding actually used
    warnings: tuple[str, ...] = ()
