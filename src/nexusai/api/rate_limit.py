"""The rate-limit dependency on every /api/v1 route (P5-04, ADR-0021).

It runs before authentication, so it reads identity from the bearer token without the database:
a request with a valid signature counts against its user and organization; anything else
(sign-in, or a bad token that authentication will reject) counts against the client address.
"""

import logging

from fastapi import Request

from nexusai.api.client_address import client_address
from nexusai.core.config import Settings
from nexusai.core.exceptions import AppError, RateLimitedError, ServiceUnavailableError
from nexusai.db.models.security import SecurityEventType, Severity
from nexusai.security.jwt import decode_access_token
from nexusai.security.rate_limit import Limit, RateLimiter
from nexusai.security.route_policy import BUDGETS, FAILS_CLOSED, RouteClass, classify
from nexusai.services.security_events import record_security_event

log = logging.getLogger(__name__)


def route_class(request: Request) -> RouteClass:
    route = request.scope.get("route")
    path = getattr(route, "path", request.url.path)
    return classify(request.method, path)


async def enforce_rate_limit(request: Request) -> None:
    settings: Settings = request.app.state.settings
    if not settings.rate_limit_enabled:
        return
    limiter: RateLimiter = request.app.state.rate_limiter
    cls = route_class(request)
    try:
        decision = await limiter.hit(_limits(request, settings, cls))
    except ServiceUnavailableError:
        if cls in FAILS_CLOSED:
            raise
        # D9: reads, chat and sign-in stay up while the limiter's store is down.
        log.warning("rate_limit_skipped", extra={"route_class": cls.value})
        claims = _claims(request, settings)
        await record_security_event(
            request.app.state.session_factory,
            event_type=SecurityEventType.STORE_UNAVAILABLE,
            severity=Severity.MEDIUM,
            source="rate_limit",
            org_id=claims[0] if claims else None,
            user_id=claims[1] if claims else None,
            detail={"route_class": cls.value, "policy": "fail_open"},
        )
        return
    if not decision.allowed:
        log.info("rate_limited", extra={"route_class": cls.value})
        raise RateLimitedError(decision.retry_after_seconds)


def _limits(request: Request, settings: Settings, cls: RouteClass) -> list[Limit]:
    budget = BUDGETS[cls]
    window = budget.window_seconds
    claims = _claims(request, settings) if cls is not RouteClass.AUTH else None
    if claims is None:
        client = client_address(request, trusted_hops=settings.trusted_proxy_hops)
        return [Limit(f"{cls.value}:ip:{client}", budget.per_user, window)]
    return [
        Limit(f"{cls.value}:user:{claims[1]}", budget.per_user, window),
        Limit(f"{cls.value}:org:{claims[0]}", budget.per_org, window),
    ]


def _claims(request: Request, settings: Settings) -> tuple[str, str] | None:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        claims = decode_access_token(settings, token)
    except AppError:
        return None
    return str(claims.org_id), str(claims.user_id)
