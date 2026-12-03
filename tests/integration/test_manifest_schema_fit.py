"""Schema-fit: the real 100-record manifest loads without loss into the Phase 2 schema."""

from collections import Counter

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.integration.manifest_loader import (
    DANGLING_REFERENCES,
    load_manifest,
    seed_manifest,
)

from nexusai.db.models.document import Document, DocumentSupersession
from nexusai.db.models.organization import Department

# Field names as they appear on the Document model.
TYPED = {
    "external_id": "document_id",
    "embedded_document_id": "embedded_document_id",
    "title": "title",
    "document_type": "document_type",
    "description": "description",
    "language": "language",
    "declared_version": "version",
    "classification": "classification",
    "classification_as_stated": "classification_as_stated",
    "access_level": "access_level",
    "access_as_stated": "access_as_stated",
    "lifecycle_status": "lifecycle_status",
}


async def test_manifest_loads_all_100_records(session: AsyncSession) -> None:
    await seed_manifest(session)
    await session.commit()
    docs = list((await session.scalars(select(Document))).all())
    assert len(docs) == 100 == len(load_manifest())
    assert Counter(d.external_id.split("-")[0] for d in docs) == {"ACB": 50, "TEL": 50}


async def test_department_counts_and_not_null(session: AsyncSession) -> None:
    await seed_manifest(session)
    await session.commit()
    names = Counter(
        (await session.scalars(select(Department.name))).all()  # one row per org+department
    )
    assert names == Counter({"HR": 2, "Finance": 2, "IT": 2})
    rows = (
        await session.execute(
            select(Department.name, Document.id).join(
                Document, Document.department_id == Department.id
            )
        )
    ).all()
    per_dept = Counter(name for name, _ in rows)
    assert per_dept == {"HR": 34, "Finance": 34, "IT": 32}


async def test_every_manifest_field_is_preserved(session: AsyncSession) -> None:
    """Requirement A: nothing is silently dropped. Snapshot is lossless; typed fields agree."""
    docs = await seed_manifest(session)
    await session.commit()
    for record in load_manifest():
        doc = docs[record["document_id"]]
        assert doc.manifest_snapshot == record, record["document_id"]
        assert len(record) == 29
        for column, key in TYPED.items():
            assert getattr(doc, column) == record[key], (record["document_id"], column)
        assert (
            doc.effective_date is None or doc.effective_date.isoformat() == record["effective_date"]
        )
        assert doc.expiration_date is None  # manifest has no expiration dates


async def test_lifecycle_and_access_distribution(session: AsyncSession) -> None:
    await seed_manifest(session)
    await session.commit()
    docs = list((await session.scalars(select(Document))).all())
    assert Counter(d.lifecycle_status for d in docs) == {
        "CURRENT": 68,
        "UNDETERMINED": 23,
        "SUPERSEDED": 8,
        "DRAFT": 1,
    }
    assert Counter(d.access_level for d in docs) == {
        "ALL_EMPLOYEES": 54,
        "NEEDS_REVIEW": 20,
        "ROLE_RESTRICTED": 15,
        "NAMED_RESTRICTED": 10,
        "PUBLIC": 1,
    }


async def test_eight_confirmed_and_one_proposed_supersession(session: AsyncSession) -> None:
    docs = await seed_manifest(session)
    await session.commit()
    by_id = {d.id: d.external_id for d in docs.values()}
    edges = list((await session.scalars(select(DocumentSupersession))).all())
    confirmed = {
        (by_id[e.older_document_id], by_id[e.newer_document_id])
        for e in edges
        if e.relationship_status == "CONFIRMED"
    }
    proposed = {
        (by_id[e.older_document_id], by_id[e.newer_document_id])
        for e in edges
        if e.relationship_status == "PROPOSED"
    }
    expected_confirmed = {
        (r["document_id"], r["superseded_by"])
        for r in load_manifest()
        if r["supersession_basis"] == "declared_by_newer_document"
    }
    assert len(confirmed) == 8 and confirmed == expected_confirmed
    assert proposed == {("ACB-FIN-013", "ACB-FIN-012")}
    assert len(edges) == 9


async def test_confirmed_superseded_documents_have_superseded_lifecycle(
    session: AsyncSession,
) -> None:
    """Consistency between edges and lifecycle, checked against the loaded data."""
    docs = await seed_manifest(session)
    await session.commit()
    for edge in (await session.scalars(select(DocumentSupersession))).all():
        older = next(d for d in docs.values() if d.id == edge.older_document_id)
        if edge.relationship_status == "CONFIRMED":
            assert older.lifecycle_status == "SUPERSEDED", older.external_id


async def test_dangling_references_are_kept_verbatim_without_edges(
    session: AsyncSession,
) -> None:
    docs = await seed_manifest(session)
    await session.commit()
    for external_id, expected in DANGLING_REFERENCES.items():
        doc = docs[external_id]
        assert doc.unresolved_supersession_refs == [{**expected, "status": "UNRESOLVED"}], (
            external_id
        )
        assert doc.manifest_snapshot["supersedes"] == []  # manifest itself declares no target
        assert "supersedes_target_not_in_corpus" in doc.manifest_snapshot["review_flags"]
    edge_docs = {
        e.older_document_id for e in (await session.scalars(select(DocumentSupersession))).all()
    } | {e.newer_document_id for e in (await session.scalars(select(DocumentSupersession))).all()}
    assert docs["ACB-HR-005"].id not in edge_docs
    assert docs["TEL-HR-004"].id not in edge_docs
