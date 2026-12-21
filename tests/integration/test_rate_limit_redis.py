"""The Redis sliding-window script against a real server (P5-04).

Opt-in: set TEST_REDIS_URL to a Redis database that may be used for tests (e.g.
redis://localhost:6379/15). Keys are random and expire within a minute.
"""

import os
import uuid

import pytest

from nexusai.security.rate_limit import Limit, RedisRateLimiter

URL = os.environ.get("TEST_REDIS_URL", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not URL, reason="UNVERIFIED: TEST_REDIS_URL is unset; Redis check not run"),
]


async def test_the_limit_holds_and_says_when_to_retry() -> None:
    limiter = RedisRateLimiter.from_url(URL)
    limits = [Limit(uuid.uuid4().hex, 2, 60)]
    try:
        results = [await limiter.hit(limits) for _ in range(3)]
    finally:
        await limiter.aclose()

    assert [r.allowed for r in results] == [True, True, False]
    assert 1 <= results[2].retry_after_seconds <= 60


async def test_a_denied_request_is_recorded_on_no_key() -> None:
    limiter = RedisRateLimiter.from_url(URL)
    user, org = uuid.uuid4().hex, uuid.uuid4().hex
    try:
        await limiter.hit([Limit(user, 1, 60), Limit(org, 3, 60)])
        for _ in range(3):
            assert not (await limiter.hit([Limit(user, 1, 60), Limit(org, 3, 60)])).allowed
        other = [Limit(uuid.uuid4().hex, 5, 60), Limit(org, 3, 60)]
        results = [(await limiter.hit(other)).allowed for _ in range(3)]
    finally:
        await limiter.aclose()

    assert results == [True, True, False]
