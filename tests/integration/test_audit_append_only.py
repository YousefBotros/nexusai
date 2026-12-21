"""P5-05: audit rows cannot be changed or removed through the ORM, by object or by statement."""

import uuid

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.db.models.audit import AuditLog, AuditLogImmutableError
from nexusai.db.models.organization import Organization
from nexusai.db.repositories.audit import AuditLogRepository
from nexusai.services.audit import audit_entry


@pytest.fixture
async def row(session: AsyncSession) -> AuditLog:
    org = Organization(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
    session.add(org)
    await session.flush()
    entry = audit_entry(org_id=org.id, actor_user_id=None, action="test.event")
    AuditLogRepository(session, org.id).add(entry)
    await session.commit()
    return entry


async def test_a_loaded_row_cannot_be_updated(session: AsyncSession, row: AuditLog) -> None:
    row.action = "test.rewritten"

    with pytest.raises(AuditLogImmutableError):
        await session.flush()


async def test_a_loaded_row_cannot_be_deleted(session: AsyncSession, row: AuditLog) -> None:
    await session.delete(row)

    with pytest.raises(AuditLogImmutableError):
        await session.flush()


@pytest.mark.parametrize(
    "statement",
    [
        update(AuditLog).values(action="test.rewritten"),
        delete(AuditLog),
    ],
    ids=["bulk-update", "bulk-delete"],
)
async def test_bulk_statements_are_refused(
    session: AsyncSession, row: AuditLog, statement: object
) -> None:
    with pytest.raises(AuditLogImmutableError):
        await session.execute(statement)  # type: ignore[call-overload]

    await session.rollback()
    assert (await session.scalars(select(AuditLog.action))).all() == ["test.event"]


async def test_the_repository_will_not_file_an_entry_under_another_organization(
    session: AsyncSession, row: AuditLog
) -> None:
    entry = audit_entry(org_id=uuid.uuid4(), actor_user_id=None, action="test.event")

    with pytest.raises(ValueError, match="different organization"):
        AuditLogRepository(session, row.org_id).add(entry)  # type: ignore[arg-type]
