"""The cache's Redis store against a real server (P9-03).

Opt-in: set TEST_REDIS_URL to a Redis database that may be used for tests (e.g.
redis://localhost:6379/15). Keys are random and expire within seconds.
"""

import os
import uuid

import pytest
import redis

from nexusai.cache import Cache, RedisStore

URL = os.environ.get("TEST_REDIS_URL", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not URL, reason="UNVERIFIED: TEST_REDIS_URL is unset; Redis check not run"),
]


def test_values_round_trip_with_their_ttl_and_counters_increment() -> None:
    store = RedisStore.from_url(URL)
    key, counter = f"test:cache:{uuid.uuid4().hex}", f"test:cache:{uuid.uuid4().hex}"
    raw = redis.Redis.from_url(URL)
    try:
        Cache(store).set("embedding", key, b"\x00\x01", ttl_seconds=5)

        assert Cache(store).get("embedding", key) == b"\x00\x01"
        assert 0 < raw.ttl(key) <= 5
        assert (store.incr(counter), store.incr(counter)) == (1, 2)
    finally:
        raw.delete(key, counter)
