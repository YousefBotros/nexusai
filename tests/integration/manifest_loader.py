"""Test-only loader: writes the real manifest into the schema (not the production importer, Task 9).

Faithful to the manifest:
  * every manifest field is preserved in `manifest_snapshot`;
  * the 8 mutually declared supersessions become CONFIRMED edges;
  * ACB-FIN-013 -> ACB-FIN-012 becomes a PROPOSED edge (basis from the manifest);
  * the two dangling references are stored as text on the document, with no edge.
"""

import datetime as dt
import hashlib
import json
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.constants import SupersessionStatus
from nexusai.db.models.document import Document, DocumentSupersession, DocumentVersion
from nexusai.db.models.organization import Department, Organization
from nexusai.db.repositories.department import DepartmentRepository
from nexusai.db.repositories.document import DocumentRepository, DocumentSupersessionRepository

MANIFEST_PATH = (
    Path(__file__).resolve().parents[2] / "data" / "manifests" / "document_manifest.json"
)

# Verified against the source PDFs (metadata block, text layer). Stored verbatim.
DANGLING_REFERENCES: dict[str, dict[str, str]] = {
    "ACB-HR-005": {
        "raw_text": "Supersedes Employee Handbook 2025 v2.1",
        "target_label": "Employee Handbook 2025 v2.1",
        "source_file": "acmebank/hr/employee_handbook_2026_v3.pdf",
        "source_field": "metadata block: 'Supersedes'",
        "manifest_review_flag": "supersedes_target_not_in_corpus",
    },
    "TEL-HR-004": {
        "raw_text": "Supersedes Employee Handbook 2024 v1.4",
        "target_label": "Employee Handbook 2024 v1.4",
        "source_file": "telcoco/hr/employee_handbook_2026_v2.pdf",
        "source_field": "metadata block: 'Supersedes'",
        "manifest_review_flag": "supersedes_target_not_in_corpus",
    },
}


def load_manifest() -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))["records"]
    return data


async def seed_manifest(session: AsyncSession) -> dict[str, Document]:
    """Create orgs, departments, documents and edges. Returns external_id -> Document."""
    records = load_manifest()
    org_ids: dict[str, Any] = {}
    dept_ids: dict[tuple[str, str], Any] = {}
    for record in records:
        code = record["organization_code"]
        if code not in org_ids:
            org = Organization(
                name=record["organization"], slug=record["organization"].lower(), is_active=True
            )
            session.add(org)
            await session.flush()
            org_ids[code] = org.id
    for record in records:
        key = (record["organization_code"], record["department_code"])
        if key not in dept_ids:
            org_id = org_ids[record["organization_code"]]
            dept = await DepartmentRepository(session, org_id).add(
                Department(name=record["department"])
            )
            dept_ids[key] = dept.id

    documents: dict[str, Document] = {}
    for record in records:
        org_id = org_ids[record["organization_code"]]
        dept_id = dept_ids[(record["organization_code"], record["department_code"])]
        refs = DANGLING_REFERENCES.get(record["document_id"])
        document = await DocumentRepository(session, org_id).add(
            Document(
                department_id=dept_id,
                external_id=record["document_id"],
                embedded_document_id=record["embedded_document_id"],
                title=record["title"],
                document_type=record["document_type"],
                description=record["description"],
                language=record["language"],
                declared_version=record["version"],
                effective_date=(
                    dt.date.fromisoformat(record["effective_date"])
                    if record["effective_date"]
                    else None
                ),
                expiration_date=(
                    dt.date.fromisoformat(record["expiration_date"])
                    if record["expiration_date"]
                    else None
                ),
                classification=record["classification"],
                classification_as_stated=record["classification_as_stated"],
                access_level=record["access_level"],
                access_as_stated=record["access_as_stated"],
                lifecycle_status=record["lifecycle_status"],
                unresolved_supersession_refs=[{**refs, "status": "UNRESOLVED"}] if refs else [],
                manifest_snapshot=record,
            )
        )
        documents[record["document_id"]] = document
        # Each manifest document is treated as already indexed: one current READY version.
        session.add(
            DocumentVersion(
                org_id=org_id,
                document_id=document.id,
                version_number=1,
                ingestion_status="READY",
                is_current=True,
                filename=record["filename"],
                relative_path=record["relative_path"],
                file_type=record["file_type"],
                size_bytes=0,
                content_sha256=hashlib.sha256(record["document_id"].encode()).hexdigest(),
            )
        )
    await session.flush()

    for record in records:
        if not record["superseded_by"]:
            continue
        org_id = org_ids[record["organization_code"]]
        basis = record["supersession_basis"]
        status = (
            SupersessionStatus.CONFIRMED
            if basis == "declared_by_newer_document"
            else SupersessionStatus.PROPOSED
        )
        await DocumentSupersessionRepository(session, org_id).add(
            DocumentSupersession(
                older_document_id=documents[record["document_id"]].id,
                newer_document_id=documents[record["superseded_by"]].id,
                relationship_status=status.value,
                basis=basis,
                note=(
                    "Mutually declared in the manifest (both documents state the link)."
                    if status is SupersessionStatus.CONFIRMED
                    else "Declared only in the draft's own status line; not confirmed."
                ),
            )
        )
    await session.flush()
    return documents
