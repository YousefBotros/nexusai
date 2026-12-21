"""One organization with a Finance department, an employee and a manager."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.user import User

EXPENSE: dict[str, Any] = {
    "category": "Hotel (domestic)",
    "amount": Decimal("180.00"),
    "currency": "USD",
    "expense_date": date(2026, 11, 3),
    "description": "Client visit",
}


@dataclass
class Org:
    org_id: uuid.UUID
    finance: uuid.UUID
    employee: uuid.UUID
    manager: uuid.UUID
    other_org: uuid.UUID


@pytest.fixture
async def org(session_factory: async_sessionmaker[AsyncSession]) -> Org:
    async with session_factory() as session:
        acme = Organization(name="Acme", slug="acme", is_active=True)
        globex = Organization(name="Globex", slug="globex", is_active=True)
        session.add_all([acme, globex])
        await session.flush()
        finance = Department(org_id=acme.id, name="Finance")
        session.add(finance)
        await session.flush()
        people = [
            User(
                org_id=acme.id,
                email=f"{name}@acme.example.com",
                full_name=name.title(),
                password_hash="x",
                department_id=finance.id,
                is_active=True,
            )
            for name in ("employee", "manager")
        ]
        session.add_all(people)
        await session.commit()
        return Org(acme.id, finance.id, people[0].id, people[1].id, globex.id)
