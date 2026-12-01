import importlib.util
from pathlib import Path

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.conftest import PASSWORD

from nexusai.core.config import Settings

_spec = importlib.util.spec_from_file_location(
    "seed_demo", Path(__file__).resolve().parents[2] / "scripts" / "seed_demo.py"
)
assert _spec and _spec.loader
seed_demo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed_demo)


async def test_seed_creates_two_isolated_tenants_and_is_idempotent(
    settings: Settings, engine: AsyncEngine, client: AsyncClient, session: AsyncSession
) -> None:
    first = await seed_demo.seed(settings, PASSWORD, engine)
    assert len(first) == 2 and all(line.startswith("create") for line in first)
    second = await seed_demo.seed(settings, PASSWORD, engine)
    assert all(line.startswith("skip") for line in second)

    tokens = {}
    for domain in ("acmebank.example.com", "telcoco.example.com"):
        resp = await client.post(
            "/api/v1/auth/token",
            data={"username": f"org_admin@{domain}", "password": PASSWORD},
        )
        assert resp.status_code == 200, resp.text
        tokens[domain] = resp.json()["access_token"]

    for domain, token in tokens.items():
        users = (
            await client.get("/api/v1/users", headers={"Authorization": f"Bearer {token}"})
        ).json()
        assert users["total"] == 5
        assert all(u["email"].endswith(domain) for u in users["items"])
