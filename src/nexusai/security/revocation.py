"""Revoked access-token ids (P5-03), keyed by `jti` with a TTL equal to the token's remaining life.

Access tokens stay stateless JWTs; this list is the one thing checked per request that can end
one before it expires (logout, refresh-token reuse). A lookup that cannot be answered fails
closed: the request is refused rather than trusting a token that might be revoked.
"""

import logging
import time
from typing import Protocol

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from nexusai.core.exceptions import ServiceUnavailableError

log = logging.getLogger(__name__)

KEY_PREFIX = "nexusai:revoked-jti:"


class RevocationList(Protocol):
    async def revoke(self, jti: str, ttl_seconds: int) -> None: ...

    async def is_revoked(self, jti: str) -> bool: ...

    async def aclose(self) -> None: ...


class RedisRevocationList:
    def __init__(self, client: "aioredis.Redis") -> None:
        self._client = client

    @classmethod
    def from_url(cls, url: str, *, timeout_s: float = 0.5) -> "RedisRevocationList":
        # Bounded like the rate limiter's (P9-07); past it the store counts as down.
        return cls(
            aioredis.from_url(url, socket_timeout=timeout_s, socket_connect_timeout=timeout_s)
        )

    async def revoke(self, jti: str, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:  # already expired: nothing left to revoke
            return
        try:
            await self._client.set(KEY_PREFIX + jti, b"1", ex=ttl_seconds)
        except RedisError as exc:
            log.warning("revocation_write_failed", extra={"error": type(exc).__name__})
            raise ServiceUnavailableError() from exc

    async def is_revoked(self, jti: str) -> bool:
        try:
            return bool(await self._client.exists(KEY_PREFIX + jti))
        except RedisError as exc:
            log.warning("revocation_check_failed", extra={"error": type(exc).__name__})
            raise ServiceUnavailableError() from exc

    async def aclose(self) -> None:
        await self._client.aclose()


class InMemoryRevocationList:
    """Process-local; for tests and single-process development only (refused in prod)."""

    def __init__(self, clock: "Clock | None" = None) -> None:
        self._expiry: dict[str, float] = {}
        self._clock = clock or time.monotonic

    async def revoke(self, jti: str, ttl_seconds: int) -> None:
        if ttl_seconds > 0:
            self._expiry[jti] = self._clock() + ttl_seconds

    async def is_revoked(self, jti: str) -> bool:
        expiry = self._expiry.get(jti)
        return expiry is not None and expiry > self._clock()

    async def aclose(self) -> None:
        return None


class Clock(Protocol):
    def __call__(self) -> float: ...
