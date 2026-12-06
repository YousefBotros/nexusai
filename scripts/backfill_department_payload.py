"""Backfill `department_id` on retained Qdrant points that were written before the field existed.

Re-indexing covers only each document's latest version, so inactive (historical) versions keep
their old payloads. This script sets the missing field from PostgreSQL, the authoritative source.
It only calls set_payload; it never re-embeds, never changes vectors or the current flag, and it
is safe to run repeatedly.

Usage: uv run python scripts/backfill_department_payload.py
"""

from __future__ import annotations

import asyncio

from qdrant_client import QdrantClient, models
from sqlalchemy import select

from nexusai.core.config import get_settings
from nexusai.db.models.document import Document, DocumentVersion
from nexusai.db.session import create_engine, create_session_factory


async def run() -> int:
    settings = get_settings()
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    client = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
    updated = 0
    try:
        async with factory() as session:
            rows = (
                await session.execute(
                    select(DocumentVersion.id, Document.department_id).join(
                        Document, Document.id == DocumentVersion.document_id
                    )
                )
            ).all()
        for version_id, department_id in rows:
            missing = client.scroll(
                collection_name=settings.qdrant_collection,
                scroll_filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="document_version_id",
                            match=models.MatchValue(value=str(version_id)),
                        )
                    ]
                ),
                limit=10000,
                with_payload=["department_id"],
            )[0]
            targets = [p.id for p in missing if "department_id" not in (p.payload or {})]
            if targets:
                client.set_payload(
                    collection_name=settings.qdrant_collection,
                    payload={"department_id": str(department_id)},
                    points=targets,
                    wait=True,
                )
                updated += len(targets)
        return updated
    finally:
        client.close()
        await engine.dispose()


if __name__ == "__main__":
    print(f"points updated: {asyncio.run(run())}")
