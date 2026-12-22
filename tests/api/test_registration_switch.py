"""P10-05: self-service registration can be turned off on a public deployment.

Open registration would let anyone create organizations that share the deployment's daily
provider budget, and take a demo organization's name before its owner does.
"""

from collections.abc import AsyncIterator

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from nexusai.api.app import create_app
from nexusai.core.config import Settings
from nexusai.db.models.organization import Organization

BODY = {
    "organization_name": "AcmeBank",
    "email": "someone@example.com",
    "password": "A-long-enough-passw0rd!",
    "full_name": "Someone",
}


@pytest_asyncio.fixture
async def closed(settings: Settings, engine: AsyncEngine) -> AsyncIterator[AsyncClient]:
    app = create_app(
        settings.model_copy(update={"registration_enabled": False}),
        engine=engine,
        readiness_checks={},
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_registration_is_open_by_default(settings: Settings) -> None:
    assert settings.registration_enabled is True


async def test_when_turned_off_registering_is_refused_and_creates_nothing(
    closed: AsyncClient, session: AsyncSession
) -> None:
    resp = await closed.post("/api/v1/auth/register", json=BODY)

    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "forbidden"
    assert await session.scalar(select(func.count()).select_from(Organization)) == 0


async def test_when_turned_off_existing_users_still_sign_in(
    client: AsyncClient, closed: AsyncClient
) -> None:
    """The open app (`client`) registers; the closed one shares the database."""
    assert (await client.post("/api/v1/auth/register", json=BODY)).status_code == 201

    resp = await closed.post(
        "/api/v1/auth/token", data={"username": BODY["email"], "password": BODY["password"]}
    )

    assert resp.status_code == 200
