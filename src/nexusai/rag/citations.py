"""Structured citations and their verification (ADR-0009).

A generated answer is a list of claims. Each claim names the retrieved chunks that support it.
Verification keeps only citations that refer to chunks actually retrieved for this answer, drops
claims left with no valid citation, and renders citations as [Document title, p.X]. Titles come
only from database records. A page is shown only when the chunk has one; nothing is invented.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, Field

from nexusai.rag.dense import RetrievedChunk

MAX_CLAIMS = 20
MAX_CITATIONS_PER_CLAIM = 10


class CitationError(RuntimeError):
    """Verification cannot proceed safely, for example when a title is missing."""


class CitationRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chunk_id: str = Field(min_length=1, max_length=128)


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=1000)
    citations: list[CitationRef] = Field(max_length=MAX_CITATIONS_PER_CLAIM)


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claims: list[Claim] = Field(max_length=MAX_CLAIMS)
    insufficient: bool = False


@dataclass(frozen=True)
class VerifiedCitation:
    chunk_id: str
    document_id: uuid.UUID
    rendered: str


@dataclass(frozen=True)
class VerifiedClaim:
    text: str
    citations: tuple[VerifiedCitation, ...]


@dataclass
class VerifiedAnswer:
    claims: list[VerifiedClaim] = field(default_factory=list)
    rejected_citations: list[str] = field(default_factory=list)
    dropped_claims: list[str] = field(default_factory=list)
    insufficient: bool = False

    @property
    def answerable(self) -> bool:
        return bool(self.claims) and not self.insufficient


def render_citation(title: str, page: int | None) -> str:
    if not title.strip():
        raise CitationError("a citation needs a document title")
    return f"[{title.strip()}, p.{page}]" if page is not None else f"[{title.strip()}]"


def verify_answer(
    answer: Answer,
    retrieved: Mapping[str, RetrievedChunk],
    titles: Mapping[uuid.UUID, str],
) -> VerifiedAnswer:
    """Keep only citations to chunks retrieved for this answer. Trust no model reference."""
    result = VerifiedAnswer(insufficient=answer.insufficient)
    for claim in answer.claims:
        valid: list[VerifiedCitation] = []
        for ref in claim.citations:
            chunk = retrieved.get(ref.chunk_id)
            if chunk is None:
                result.rejected_citations.append(ref.chunk_id)
                continue
            if chunk.document_id not in titles:
                raise CitationError("a retrieved document has no title record; refusing to cite it")
            valid.append(
                VerifiedCitation(
                    chunk_id=ref.chunk_id,
                    document_id=chunk.document_id,
                    rendered=render_citation(titles[chunk.document_id], chunk.page),
                )
            )
        if valid:
            result.claims.append(VerifiedClaim(text=claim.text, citations=tuple(valid)))
        else:
            result.dropped_claims.append(claim.text)
    return result
