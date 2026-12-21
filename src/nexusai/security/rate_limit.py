"""Sliding-window rate limiter (P5-04, ADR-0021).

A sliding log: every allowed request is one timestamped entry; a request is allowed only if
every key it counts against (user and organization) is under its limit for the last window.
The Redis version runs as one Lua script, so the check-and-add is atomic across app workers,
and it uses the Redis server's clock, so app servers with skewed clocks agree.
"""

import logging
import math
import time
import uuid
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from nexusai.core.exceptions import ServiceUnavailableError

log = logging.getLogger(__name__)

KEY_PREFIX = "nexusai:rl:"


@dataclass(frozen=True)
class Limit:
    key: str
    limit: int
    window_seconds: int


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after_seconds: int = 0


class RateLimiter(Protocol):
    async def hit(self, limits: Sequence[Limit]) -> Decision: ...

    async def aclose(self) -> None: ...


# KEYS: one sorted set per limit. ARGV: member, then (limit, window_ms) per key.
# Returns {1, 0} when allowed (and records the hit on every key), else {0, retry_after_ms}.
_SCRIPT = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local wait = 0
for i, key in ipairs(KEYS) do
  local limit = tonumber(ARGV[2 * i])
  local window = tonumber(ARGV[2 * i + 1])
  redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
  if redis.call('ZCARD', key) >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local w = tonumber(oldest[2]) + window - now
    if w > wait then wait = w end
  end
end
if wait > 0 then return {0, wait} end
for i, key in ipairs(KEYS) do
  redis.call('ZADD', key, now, ARGV[1])
  redis.call('PEXPIRE', key, tonumber(ARGV[2 * i + 1]))
end
return {1, 0}
"""


class RedisRateLimiter:
    def __init__(self, client: "aioredis.Redis") -> None:
        self._client = client
        self._script = client.register_script(_SCRIPT)

    @classmethod
    def from_url(cls, url: str, *, timeout_s: float = 0.5) -> "RedisRateLimiter":
        # A bounded wait (P9-07): a Redis that accepts and then hangs must not hold every request
        # far longer than this; past it the store counts as down and D9 applies.
        return cls(
            aioredis.from_url(url, socket_timeout=timeout_s, socket_connect_timeout=timeout_s)
        )

    async def hit(self, limits: Sequence[Limit]) -> Decision:
        keys = [KEY_PREFIX + item.key for item in limits]
        args: list[str | int] = [uuid.uuid4().hex]
        for item in limits:
            args += [item.limit, item.window_seconds * 1000]
        try:
            allowed, wait_ms = await self._script(keys=keys, args=args)
        except RedisError as exc:
            log.warning("rate_limit_store_failed", extra={"error": type(exc).__name__})
            raise ServiceUnavailableError() from exc
        return Decision(allowed=bool(allowed), retry_after_seconds=math.ceil(int(wait_ms) / 1000))

    async def aclose(self) -> None:
        await self._client.aclose()


class InMemoryRateLimiter:
    """Process-local; for tests and single-process development only (refused in prod)."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._clock = clock or time.monotonic

    async def hit(self, limits: Sequence[Limit]) -> Decision:
        now = self._clock()
        wait = 0.0
        for item in limits:
            hits = self._hits.setdefault(item.key, deque())
            while hits and hits[0] <= now - item.window_seconds:
                hits.popleft()
            if len(hits) >= item.limit:
                wait = max(wait, hits[0] + item.window_seconds - now)
        if wait > 0:
            return Decision(allowed=False, retry_after_seconds=math.ceil(wait))
        for item in limits:
            self._hits[item.key].append(now)
        return Decision(allowed=True)

    async def aclose(self) -> None:
        return None
