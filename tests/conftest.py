import os
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio
from argon2 import PasswordHasher
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import nexusai.db.models  # noqa: F401
from nexusai.api.app import create_app
from nexusai.core.config import Environment, Settings
from nexusai.db.base import Base
from nexusai.db.reference import ensure_roles
from nexusai.db.session import create_engine, create_session_factory
from nexusai.security import passwords

# Default: fast in-memory SQLite. CI points this at a real Postgres service.
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "sqlite+aiosqlite://")
IS_POSTGRES = TEST_DATABASE_URL.startswith("postgresql")
PASSWORD = "correct-horse-battery"


@pytest.fixture(autouse=True)
def _storage_never_touches_the_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Any Settings() built without an explicit storage root gets a temporary one, so no test
    can write uploads into the repository checkout."""
    from nexusai.core.config import get_settings

    monkeypatch.setenv("STORAGE_ROOT", str(tmp_path / "default-storage"))
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _no_process_state_between_tests() -> Iterator[None]:
    """create_app installs process-wide token caps and breakers; never let one test's state
    reach another."""
    from nexusai.cache import reset_memory_cache
    from nexusai.observability.budget import reset_provider_budget
    from nexusai.resilience import reset_breakers

    yield
    reset_provider_budget()
    reset_breakers()  # a breaker one test opened must not fail the next test fast
    reset_memory_cache()


@pytest.fixture(autouse=True)
def _cheap_password_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    cheap = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    monkeypatch.setattr(passwords, "_hasher", cheap)
    monkeypatch.setattr(passwords, "_DUMMY_HASH", cheap.hash("dummy"))


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,  # never read a developer's .env in tests
        app_env=Environment.TEST,
        database_url=TEST_DATABASE_URL,
        jwt_secret_key="test-secret-key-0123456789-0123456789",
        log_level="WARNING",
        storage_root=str(tmp_path / "storage"),  # uploads never touch the repository
        security_state_backend="memory",  # no Redis in unit tests; tests/integration covers Redis
    )


@pytest_asyncio.fixture
async def engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with create_session_factory(engine)() as session:
        await ensure_roles(session)
    yield engine
    await engine.dispose()


@pytest.fixture
def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return create_session_factory(engine)


@pytest_asyncio.fixture
async def session(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with session_factory() as s:
        yield s


@pytest_asyncio.fixture
async def client(settings: Settings, engine: AsyncEngine) -> AsyncIterator[AsyncClient]:
    app = create_app(settings, engine=engine, readiness_checks={})
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@dataclass
class Tenant:
    org_id: uuid.UUID
    user_id: uuid.UUID
    email: str
    token: str

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


class Api:
    def __init__(self, client: AsyncClient) -> None:
        self.client = client

    async def register(self, org: str, email: str, password: str = PASSWORD) -> Tenant:
        resp = await self.client.post(
            "/api/v1/auth/register",
            json={
                "organization_name": org,
                "email": email,
                "password": password,
                "full_name": f"Admin of {org}",
            },
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        token = await self.login(email, password)
        return Tenant(
            org_id=uuid.UUID(data["organization"]["id"]),
            user_id=uuid.UUID(data["user"]["id"]),
            email=email,
            token=token,
        )

    async def login(self, email: str, password: str = PASSWORD) -> str:
        resp = await self.client.post(
            "/api/v1/auth/token", data={"username": email, "password": password}
        )
        assert resp.status_code == 200, resp.text
        token: str = resp.json()["access_token"]
        return token

    async def add_user(self, admin: Tenant, email: str, roles: list[str]) -> Tenant:
        resp = await self.client.post(
            "/api/v1/users",
            headers=admin.headers,
            json={"email": email, "password": PASSWORD, "full_name": "Some User", "roles": roles},
        )
        assert resp.status_code == 201, resp.text
        return Tenant(
            org_id=admin.org_id,
            user_id=uuid.UUID(resp.json()["id"]),
            email=email,
            token=await self.login(email),
        )


@pytest.fixture
def api(client: AsyncClient) -> Api:
    return Api(client)
