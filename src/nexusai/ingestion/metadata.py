"""Deterministic, trust-aware metadata for document chunks.

Business metadata and permissions come from Postgres, never from document text.
Only language is inferred from the parsed text, and uncertain results remain null.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any

from nexusai.ingestion.chunking import DocumentChunk
from nexusai.ingestion.models import ParsedDocument, TableBlock, TextBlock

_ARABIC = re.compile(r"[\u0600-\u06ff]")
_LATIN = re.compile(r"[A-Za-z]")


@dataclass(frozen=True, slots=True)
class DocumentMetadata:
    title: str
    document_type: str
    department_id: uuid.UUID
    language: str | None
    effective_date: date | None
    version_number: int
    org_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    access_level: str
    classification: str
    is_current: bool = False


def detect_language(document: ParsedDocument) -> str | None:
    """Return a conservative script-level language hint (ar/en), otherwise None."""
    text_parts: list[str] = []
    for block in document.blocks:
        if isinstance(block, TextBlock):
            text_parts.append(block.text)
        elif isinstance(block, TableBlock):
            text_parts.extend(" ".join(row) for row in block.rows)
    text = " ".join(text_parts)
    arabic = len(_ARABIC.findall(text))
    latin = len(_LATIN.findall(text))
    total = arabic + latin
    if total < 30:
        return None
    if arabic / total >= 0.9:
        return "ar"
    if latin / total >= 0.9:
        return "en"
    return None


def deterministic_point_id(document_version_id: uuid.UUID, chunk_index: int) -> str:
    """Stable Qdrant UUID for one chunk in one immutable document version."""
    digest = hashlib.sha256(f"{document_version_id}:{chunk_index}".encode()).hexdigest()
    return str(uuid.UUID(digest[:32]))


def build_chunk_payload(
    metadata: DocumentMetadata, chunk: DocumentChunk, *, is_current: bool | None = None
) -> dict[str, Any]:
    """Build the minimal safe Qdrant payload, with no copied ACL grants.

    ADR-0012 keeps grants authoritative in Postgres. Qdrant receives identity and
    lifecycle filter fields only; callers must resolve readable document IDs first.
    """
    current_state = metadata.is_current if is_current is None else is_current
    return {
        "org_id": str(metadata.org_id),
        "department_id": str(metadata.department_id),
        "document_id": str(metadata.document_id),
        "document_version_id": str(metadata.document_version_id),
        "is_current": current_state,
        "document_type": metadata.document_type,
        # YYYYMMDD integer, so Qdrant can apply a numeric range. Null when the document has no date.
        "effective_date_int": _as_yyyymmdd(metadata.effective_date),
        "chunk_index": chunk.index,
        "page": chunk.page,
        "section": chunk.section,
        "text": chunk.text,
    }


def _as_yyyymmdd(value: date | None) -> int | None:
    return None if value is None else value.year * 10000 + value.month * 100 + value.day
