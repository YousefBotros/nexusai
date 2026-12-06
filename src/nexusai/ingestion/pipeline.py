"""Run the deterministic parse, clean, and chunk stages for one document."""

from dataclasses import dataclass
from typing import Literal

from nexusai.ingestion.chunking import (
    DEFAULT_CHUNKING_CONFIG,
    ChunkingConfig,
    DocumentChunk,
    chunk_document,
)
from nexusai.ingestion.cleaning import CleaningAction, clean_document
from nexusai.ingestion.models import ParsedDocument
from nexusai.ingestion.registry import parse_document

ChunkingStrategy = Literal["recursive", "structure"]


@dataclass(frozen=True)
class ProcessedDocument:
    """Output of the local processing stages, ready for metadata and indexing."""

    document: ParsedDocument
    chunks: tuple[DocumentChunk, ...]
    cleaning_actions: tuple[CleaningAction, ...]
    chunking_strategy: ChunkingStrategy


def process_document(
    filename: str,
    content: bytes,
    *,
    strategy: ChunkingStrategy = "recursive",
    chunking_config: ChunkingConfig = DEFAULT_CHUNKING_CONFIG,
) -> ProcessedDocument:
    """Parse, clean, then chunk a document without performing external I/O.

    The order is deliberate: chunking operates on normalized content, and each chunk
    retains the page/section/source-block provenance produced by the earlier stages.
    """
    parsed = parse_document(filename, content)
    cleaning_result = clean_document(parsed)
    chunks = chunk_document(cleaning_result.document, strategy, chunking_config)
    return ProcessedDocument(
        document=cleaning_result.document,
        chunks=tuple(chunks),
        cleaning_actions=cleaning_result.actions,
        chunking_strategy=strategy,
    )
