"""The Qdrant payload carries the department identifier that the master plan requires."""

import uuid
from datetime import date

from nexusai.ingestion.chunking import DocumentChunk
from nexusai.ingestion.metadata import DocumentMetadata, build_chunk_payload


def test_chunk_payload_includes_org_department_document_and_version() -> None:
    meta = DocumentMetadata(
        title="Limits",
        document_type="policy",
        department_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        language="en",
        effective_date=date(2026, 1, 1),
        version_number=2,
        org_id=uuid.UUID("22222222-2222-2222-2222-222222222222"),
        document_id=uuid.UUID("33333333-3333-3333-3333-333333333333"),
        document_version_id=uuid.UUID("44444444-4444-4444-4444-444444444444"),
        access_level="ALL_EMPLOYEES",
        classification="INTERNAL",
        is_current=True,
    )
    chunk = DocumentChunk(index=0, text="The limit is 5000.", page=1, section=None)
    payload = build_chunk_payload(meta, chunk)
    assert payload["department_id"] == "11111111-1111-1111-1111-111111111111"
    assert payload["org_id"] == "22222222-2222-2222-2222-222222222222"
    assert payload["document_version_id"] == "44444444-4444-4444-4444-444444444444"
    assert payload["is_current"] is True
    assert "acl" not in payload and "grants" not in payload  # ADR-0012: no copied grants
