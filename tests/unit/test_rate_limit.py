"""P5-04: route classification and the in-memory sliding window (the Redis script is covered in
tests/integration/test_rate_limit_redis.py)."""

import pytest

from nexusai.security.rate_limit import InMemoryRateLimiter, Limit
from nexusai.security.route_policy import FAILS_CLOSED, RouteClass, classify


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("POST", "/api/v1/auth/token", RouteClass.AUTH),
        ("POST", "/api/v1/auth/refresh", RouteClass.AUTH),
        ("POST", "/api/v1/auth/register", RouteClass.AUTH),
        ("POST", "/api/v1/auth/logout", RouteClass.WRITE),
        ("GET", "/api/v1/auth/me", RouteClass.READ),
        ("POST", "/api/v1/answers", RouteClass.CHAT),
        ("POST", "/api/v1/answers/stream", RouteClass.CHAT),
        ("POST", "/api/v1/agent/runs", RouteClass.AGENT_RUN),
        ("GET", "/api/v1/agent/runs/{run_id}", RouteClass.READ),
        ("POST", "/api/v1/documents", RouteClass.UPLOAD),
        ("POST", "/api/v1/documents/{document_id}/versions", RouteClass.UPLOAD),
        ("POST", "/api/v1/approvals/{approval_id}/decision", RouteClass.WRITE),
        ("DELETE", "/api/v1/documents/{document_id}", RouteClass.WRITE),
    ],
)
def test_routes_are_classified(method: str, path: str, expected: RouteClass) -> None:
    assert classify(method, path) is expected


def test_d9_fails_closed_for_upload_and_workflow_submission_only_among_named_classes() -> None:
    assert {RouteClass.UPLOAD, RouteClass.AGENT_RUN} <= FAILS_CLOSED
    assert not {RouteClass.READ, RouteClass.CHAT, RouteClass.AUTH} & FAILS_CLOSED


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_the_window_slides_rather_than_resetting() -> None:
    clock = Clock()
    limiter = InMemoryRateLimiter(clock=clock)
    limit = [Limit("k", 2, 60)]
    assert (await limiter.hit(limit)).allowed
    clock.now += 30
    assert (await limiter.hit(limit)).allowed

    clock.now += 29  # 59s after the first hit: both still in the window
    denied = await limiter.hit(limit)
    clock.now += 2  # 61s after the first hit: it has slid out
    allowed = await limiter.hit(limit)

    assert (denied.allowed, denied.retry_after_seconds) == (False, 1)
    assert allowed.allowed


async def test_a_denied_request_is_not_counted_against_its_other_keys() -> None:
    limiter = InMemoryRateLimiter(clock=Clock())
    user_full = [Limit("user", 1, 60), Limit("org", 5, 60)]
    await limiter.hit(user_full)

    for _ in range(3):
        assert not (await limiter.hit(user_full)).allowed

    others = [Limit("other-user", 5, 60), Limit("org", 5, 60)]
    results = [(await limiter.hit(others)).allowed for _ in range(5)]
    assert results == [True, True, True, True, False]  # org saw 1 + 4, not 1 + 3 denied + 4
