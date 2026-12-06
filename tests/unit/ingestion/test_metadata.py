from uuid import uuid4

from nexusai.core.constants import FileType
from nexusai.ingestion.chunking import DocumentChunk
from nexusai.ingestion.metadata import (
    DocumentMetadata,
    build_chunk_payload,
    detect_language,
    deterministic_point_id,
)
from nexusai.ingestion.models import ParsedDocument, TextBlock


def test_detect_language_arabic_text() -> None:
    document = ParsedDocument(
        file_type=FileType.TXT,
        blocks=(TextBlock("هذه سياسة الموارد البشرية وتوضح قواعد الإجازات السنوية للموظفين"),),
    )
    assert detect_language(document) == "ar"


def test_detect_language_english_text() -> None:
    document = ParsedDocument(
        file_type=FileType.TXT,
        blocks=(
            TextBlock("This policy describes employee annual leave and approval requirements."),
        ),
    )
    assert detect_language(document) == "en"


def test_detect_language_returns_none_for_short_or_ambiguous_text() -> None:
    short = ParsedDocument(file_type=FileType.TXT, blocks=(TextBlock("Hi"),))
    mixed = ParsedDocument(
        file_type=FileType.TXT,
        blocks=(TextBlock("English العربية mixed together with different scripts and terms"),),
    )
    assert detect_language(short) is None
    assert detect_language(mixed) is None


def test_chunk_payload_uses_postgres_identity_and_does_not_copy_acl_grants() -> None:
    org_id, document_id, version_id, department_id = (uuid4() for _ in range(4))
    metadata = DocumentMetadata(
        title="HR Policy",
        document_type="policy",
        department_id=department_id,
        language="en",
        effective_date=None,
        version_number=2,
        org_id=org_id,
        document_id=document_id,
        document_version_id=version_id,
        access_level="ROLE_RESTRICTED",
        classification="CONFIDENTIAL",
        is_current=False,
    )
    chunk = DocumentChunk("The policy text", 3, page=4, section=None)
    payload = build_chunk_payload(metadata, chunk)
    assert payload == {
        "org_id": str(org_id),
        "department_id": str(department_id),
        "document_id": str(document_id),
        "document_version_id": str(version_id),
        "is_current": False,
        "document_type": "policy",
        "effective_date_int": None,
        "chunk_index": 3,
        "page": 4,
        "section": None,
        "text": "The policy text",
    }
    assert "acl" not in payload
    assert "access_level" not in payload


def test_chunk_payload_preserves_current_state_during_reindex() -> None:
    org_id, document_id, version_id, department_id = (uuid4() for _ in range(4))
    metadata = DocumentMetadata(
        title="Policy",
        document_type="policy",
        department_id=department_id,
        language="en",
        effective_date=None,
        version_number=1,
        org_id=org_id,
        document_id=document_id,
        document_version_id=version_id,
        access_level="ALL_EMPLOYEES",
        classification="INTERNAL",
        is_current=True,
    )
    payload = build_chunk_payload(metadata, DocumentChunk("content", 0))
    assert payload["is_current"] is True


def test_qdrant_point_ids_are_deterministic_and_version_scoped() -> None:
    version_id = uuid4()
    point_id = deterministic_point_id(version_id, 5)
    assert point_id == deterministic_point_id(version_id, 5)
    assert point_id != deterministic_point_id(version_id, 6)
    assert point_id != deterministic_point_id(uuid4(), 5)
