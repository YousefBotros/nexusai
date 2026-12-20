"""Citation verification: every citation must refer to a chunk retrieved for this answer."""

from __future__ import annotations

import uuid

import pytest

from nexusai.rag.citations import (
    Answer,
    CitationError,
    CitationRef,
    Claim,
    render_citation,
    verify_answer,
)
from nexusai.rag.dense import RetrievedChunk

DOC_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
DOC_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")


def chunk(point: str, doc: uuid.UUID, page: int | None) -> RetrievedChunk:
    return RetrievedChunk(
        point_id=point,
        org_id=uuid.uuid4(),
        document_id=doc,
        document_version_id=uuid.uuid4(),
        chunk_index=0,
        page=page,
        section=None,
        text="t",
        score=0.9,
    )


RETRIEVED = {"c1": chunk("c1", DOC_A, 3), "c2": chunk("c2", DOC_B, None)}
TITLES = {DOC_A: "Travel Policy", DOC_B: "Leave Policy"}


def claim(text: str, *refs: str) -> Claim:
    return Claim(text=text, citations=[CitationRef(chunk_id=r) for r in refs])


def test_valid_citations_are_rendered_with_title_and_page() -> None:
    result = verify_answer(Answer(claims=[claim("The limit is 5000.", "c1")]), RETRIEVED, TITLES)
    assert result.answerable
    assert result.claims[0].citations[0].rendered == "[Travel Policy, p.3]"


def test_a_missing_page_is_omitted_not_invented() -> None:
    result = verify_answer(Answer(claims=[claim("Leave is 25 days.", "c2")]), RETRIEVED, TITLES)
    assert result.claims[0].citations[0].rendered == "[Leave Policy]"


def test_a_citation_to_an_unretrieved_chunk_is_rejected() -> None:
    result = verify_answer(Answer(claims=[claim("Fabricated.", "c999")]), RETRIEVED, TITLES)
    assert result.rejected_citations == ["c999"]
    assert result.dropped_claims == ["Fabricated."]
    assert not result.claims and not result.answerable


def test_a_claim_keeps_its_valid_citations_and_drops_the_invalid_ones() -> None:
    result = verify_answer(Answer(claims=[claim("Mixed.", "c1", "c999")]), RETRIEVED, TITLES)
    assert [c.chunk_id for c in result.claims[0].citations] == ["c1"]
    assert result.rejected_citations == ["c999"]


def test_a_claim_without_any_citation_is_dropped_as_unsupported() -> None:
    result = verify_answer(Answer(claims=[claim("No source.")]), RETRIEVED, TITLES)
    assert result.dropped_claims == ["No source."] and not result.claims


def test_a_missing_title_record_is_refused_rather_than_guessed() -> None:
    with pytest.raises(CitationError, match="no title record"):
        verify_answer(Answer(claims=[claim("x", "c1")]), RETRIEVED, {DOC_B: "Leave Policy"})


def test_an_empty_title_is_refused() -> None:
    with pytest.raises(CitationError):
        render_citation("   ", 1)


def test_an_insufficient_answer_is_never_answerable() -> None:
    answer = Answer(claims=[claim("Partial.", "c1")], insufficient=True)
    result = verify_answer(answer, RETRIEVED, TITLES)
    assert not result.answerable


def test_an_answer_with_no_claims_is_not_answerable() -> None:
    assert not verify_answer(Answer(claims=[]), RETRIEVED, TITLES).answerable


def test_the_schema_rejects_unknown_fields() -> None:
    with pytest.raises(ValueError):
        Answer.model_validate({"claims": [], "confidence": 0.99})


def test_the_schema_bounds_claims_and_citations() -> None:
    with pytest.raises(ValueError):
        Claim(text="x", citations=[CitationRef(chunk_id="c")] * 11)
    with pytest.raises(ValueError):
        Answer(claims=[claim("x", "c1")] * 21)
