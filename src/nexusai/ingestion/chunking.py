"""Document chunking strategies that preserve source structure and provenance."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Protocol

from nexusai.ingestion.models import ParsedDocument, TableBlock, TextBlock


@dataclass(frozen=True, slots=True)
class DocumentChunk:
    """A searchable text unit with enough metadata to trace it to its source."""

    text: str
    index: int
    page: int | None = None
    section: str | None = None
    source_block: int | None = None
    metadata: dict[str, str | int | None] | None = None


class Chunker(Protocol):
    def chunk(self, document: ParsedDocument) -> list[DocumentChunk]:
        """Split a parsed document into ordered, non-empty chunks."""
        ...


@dataclass(frozen=True, slots=True)
class ChunkingConfig:
    chunk_size: int = 1200
    chunk_overlap: int = 150

    def __post_init__(self) -> None:
        if self.chunk_size < 1:
            raise ValueError("chunk_size must be positive")
        if self.chunk_overlap < 0:
            raise ValueError("chunk_overlap cannot be negative")
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap must be smaller than chunk_size")


DEFAULT_CHUNKING_CONFIG = ChunkingConfig()


class RecursiveChunker:
    """Character-bounded chunks, preferring paragraph and sentence boundaries."""

    def __init__(self, config: ChunkingConfig = DEFAULT_CHUNKING_CONFIG) -> None:
        self.config = config

    def chunk(self, document: ParsedDocument) -> list[DocumentChunk]:
        chunks: list[DocumentChunk] = []
        for block_index, block in enumerate(document.blocks):
            if isinstance(block, TextBlock):
                parts = _recursive_split(block.text, self.config)
                for text in parts:
                    chunks.append(
                        DocumentChunk(
                            text=text,
                            index=len(chunks),
                            page=block.page,
                            source_block=block_index,
                            metadata={"page": block.page, "source_block": block_index},
                        )
                    )
            else:
                for text in _table_rows_as_text(block):
                    for part in _recursive_split(text, self.config):
                        chunks.append(
                            DocumentChunk(
                                text=part,
                                index=len(chunks),
                                page=block.page,
                                source_block=block_index,
                                metadata={"page": block.page, "source_block": block_index},
                            )
                        )
        return chunks


_HEADING_NUMBER = re.compile(r"^(?:\d+(?:\.\d+)*[.)]?\s+|[A-Z][.)]\s+)")


def _is_heading(line: str) -> bool:
    candidate = line.strip()
    if not candidate or len(candidate) > 120 or len(candidate.split()) > 14:
        return False
    if candidate.endswith((".", ",", ";", ":")):
        return False
    if _HEADING_NUMBER.match(candidate):
        return True
    letters = [char for char in candidate if char.isalpha()]
    return bool(letters) and len(letters) >= 4 and all(char.isupper() for char in letters)


class StructureAwareChunker:
    """Keep heading-led sections and table rows together where practical."""

    def __init__(self, config: ChunkingConfig = DEFAULT_CHUNKING_CONFIG) -> None:
        self.config = config

    def chunk(self, document: ParsedDocument) -> list[DocumentChunk]:
        chunks: list[DocumentChunk] = []
        section: str | None = None
        for block_index, block in enumerate(document.blocks):
            if isinstance(block, TextBlock):
                lines = block.text.splitlines()
                body: list[str] = []
                for line in lines:
                    if _is_heading(line):
                        if body:
                            chunks.extend(
                                self._make_chunks(
                                    "\n".join(body), block.page, section, block_index, len(chunks)
                                )
                            )
                            body = []
                        section = line.strip()
                    elif line.strip():
                        body.append(line.strip())
                if body:
                    chunks.extend(
                        self._make_chunks(
                            "\n".join(body), block.page, section, block_index, len(chunks)
                        )
                    )
            else:
                for text in _table_rows_as_text(block):
                    chunks.extend(
                        self._make_chunks(text, block.page, section, block_index, len(chunks))
                    )
        return chunks

    def _make_chunks(
        self,
        text: str,
        page: int | None,
        section: str | None,
        source_block: int,
        start_index: int,
    ) -> list[DocumentChunk]:
        contextual_text = f"{section}\n{text}" if section else text
        return [
            DocumentChunk(
                text=part,
                index=start_index + offset,
                page=page,
                section=section,
                source_block=source_block,
                metadata={
                    "page": page,
                    "section": section,
                    "source_block": source_block,
                },
            )
            for offset, part in enumerate(_recursive_split(contextual_text, self.config))
        ]


def chunk_document(
    document: ParsedDocument,
    strategy: Literal["recursive", "structure"] = "recursive",
    config: ChunkingConfig = DEFAULT_CHUNKING_CONFIG,
) -> list[DocumentChunk]:
    """Convenience entry point for the two supported chunking strategies."""
    if strategy == "recursive":
        return RecursiveChunker(config).chunk(document)
    if strategy == "structure":
        return StructureAwareChunker(config).chunk(document)
    raise ValueError(f"unsupported chunking strategy: {strategy}")


def _recursive_split(text: str, config: ChunkingConfig) -> list[str]:
    """Split at the best available boundary, with bounded overlap between windows."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= config.chunk_size:
        return [text]

    separators = ("\n\n", "\n", ". ", " ")
    chunks: list[str] = []
    start = 0
    while start < len(text):
        hard_end = min(start + config.chunk_size, len(text))
        end = hard_end
        if hard_end < len(text):
            for separator in separators:
                boundary = text.rfind(separator, start + config.chunk_size // 2, hard_end)
                if boundary != -1:
                    end = boundary + len(separator)
                    break
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(text):
            break

        next_start = max(start + 1, end - config.chunk_overlap)
        # Avoid beginning a chunk halfway through a word.
        whitespace = text.find(" ", next_start, min(next_start + 80, len(text)))
        newline = text.find("\n", next_start, min(next_start + 80, len(text)))
        candidates = [position for position in (whitespace, newline) if position != -1]
        if candidates:
            next_start = min(candidates) + 1
        start = next_start
    return chunks


def _table_rows_as_text(table: TableBlock) -> list[str]:
    """Render each table row with column labels instead of flattening the whole grid."""
    rendered: list[str] = []
    for _row_index, row in enumerate(table.rows):
        cells = [cell.strip() for cell in row]
        if not any(cells):
            continue
        if table.columns:
            fields = [
                f"{table.columns[index]}: {value}"
                if index < len(table.columns) and table.columns[index].strip()
                else value
                for index, value in enumerate(cells)
                if value
            ]
            row_text = " | ".join(fields)
        else:
            row_text = " | ".join(value for value in cells if value)
        if row_text:
            rendered.append(row_text)
    return rendered
