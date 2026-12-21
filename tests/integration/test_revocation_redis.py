"""The Redis revocation list against a real server (P5-03).

Opt-in: set TEST_REDIS_URL to a Redis database that may be used for tests (e.g.
redis://localhost:6379/15). Keys are random and expire within seconds.
"""

import os
import uuid

import pytest
import redis.asyncio as aioredis

from nexusai.security.revocation import KEY_PREFIX, RedisRevocationList

URL = os.environ.get("TEST_REDIS_URL", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not URL, reason="UNVERIFIED: TEST_REDIS_URL is unset; Redis check not run"),
]


async def test_a_revoked_id_is_seen_and_expires_with_its_ttl() -> None:
    revocations = RedisRevocationList.from_url(URL)
    jti = uuid.uuid4().hex
    try:
        assert await revocations.is_revoked(jti) is False

        await revocations.revoke(jti, 30)

        assert await revocations.is_revoked(jti) is True
        client = aioredis.from_url(URL)
        assert 0 < await client.ttl(KEY_PREFIX + jti) <= 30
        await client.aclose()
    finally:
        await revocations.aclose()


async def test_an_already_expired_token_is_not_written() -> None:
    revocations = RedisRevocationList.from_url(URL)
    jti = uuid.uuid4().hex
    try:
        await revocations.revoke(jti, 0)

        assert await revocations.is_revoked(jti) is False
    finally:
        await revocations.aclose()
