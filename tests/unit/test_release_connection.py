"""`release_connection` ends a read-only transaction and leaves pending writes alone (P7-07)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.db.models.organization import Organization
from nexusai.db.session import release_connection


async def test_a_read_only_transaction_is_ended(session: AsyncSession) -> None:
    await session.scalars(select(Organization))
    assert session.in_transaction()

    await release_connection(session)

    assert not session.in_transaction()


async def test_pending_writes_keep_the_transaction_open(session: AsyncSession) -> None:
    session.add(Organization(name="Pending", slug="pending"))
    await session.flush()
    session.add(Organization(name="Unflushed", slug="unflushed"))

    await release_connection(session)

    assert session.in_transaction()
    await session.rollback()
    assert (await session.scalars(select(Organization))).all() == []


async def test_loaded_objects_stay_usable_after_release(session: AsyncSession) -> None:
    session.add(Organization(name="Acme", slug="acme"))
    await session.commit()
    org = (await session.scalars(select(Organization))).one()

    await release_connection(session)

    assert org.slug == "acme"  # expire_on_commit=False: no lazy reload needed
