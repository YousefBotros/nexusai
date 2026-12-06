"""Phase 0 smoke test: verify local infra and external services respond.

Usage: `make smoke` (after `make up` and filling in .env).
Checks that need an API key are SKIPPED when the key is empty.
Exit code is non-zero if any non-skipped check fails.
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Callable

import httpx
import redis
from dotenv import load_dotenv
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

load_dotenv()

SKIP = "SKIP"


def check_redis() -> str:
    r = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    r.set("nexus:smoke", "ok", ex=30)
    assert r.get("nexus:smoke") == b"ok"
    return "set/get ok"


def check_qdrant() -> str:
    client = QdrantClient(
        url=os.getenv("QDRANT_URL", "http://localhost:6333"),
        api_key=os.getenv("QDRANT_API_KEY") or None,
    )
    name = f"smoke_{uuid.uuid4().hex[:8]}"
    client.create_collection(name, vectors_config=VectorParams(size=4, distance=Distance.COSINE))
    try:
        client.upsert(name, [PointStruct(id=1, vector=[0.1, 0.2, 0.3, 0.4], payload={"k": "v"})])
        hits = client.query_points(name, query=[0.1, 0.2, 0.3, 0.4], limit=1).points
        assert hits and hits[0].payload == {"k": "v"}
    finally:
        client.delete_collection(name)
    return "upsert/query ok"


def check_postgres() -> str:
    import asyncio

    import asyncpg

    dsn = os.getenv("DATABASE_URL", "").replace("+asyncpg", "")

    async def run() -> str:
        conn = await asyncpg.connect(dsn)
        try:
            return str(await conn.fetchval("select 1"))
        finally:
            await conn.close()

    assert asyncio.run(run()) == "1"
    return "select 1 ok"


def check_jina_embed() -> str:
    key = os.getenv("JINA_API_KEY")
    if not key:
        return SKIP
    model = os.getenv("JINA_EMBED_MODEL", "jina-embeddings-v3")  # verify in Jina docs
    resp = httpx.post(
        "https://api.jina.ai/v1/embeddings",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": model,
            "task": "retrieval.passage",
            "dimensions": int(os.getenv("JINA_EMBED_DIMENSIONS", "1024")),
            "normalized": True,
            "input": ["NexusAI smoke test"],
        },
        timeout=30,
    )
    resp.raise_for_status()
    dim = len(resp.json()["data"][0]["embedding"])
    return f"{model}: dim={dim}"


def check_gemini() -> str:
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        return SKIP
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")  # verify in Gemini docs
    resp = httpx.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"x-goog-api-key": key},
        json={"contents": [{"parts": [{"text": "Reply with the single word: pong"}]}]},
        timeout=30,
    )
    resp.raise_for_status()
    text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
    return f"{model}: {text.strip()[:30]!r}"


CHECKS: list[tuple[str, Callable[[], str]]] = [
    ("redis", check_redis),
    ("qdrant", check_qdrant),
    ("postgres", check_postgres),
    ("jina-embed", check_jina_embed),
    ("gemini", check_gemini),
]


def main() -> int:
    failed = 0
    for name, fn in CHECKS:
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001 - report every failure, keep going
            failed += 1
            print(f"FAIL  {name:<11} {type(exc).__name__}: {exc}")
        else:
            status = "SKIP" if result == SKIP else "OK  "
            detail = "" if result == SKIP else result
            print(f"{status}  {name:<11} {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
