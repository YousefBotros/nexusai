"""How each API route is treated by the Redis-backed controls (ADR-0021).

One classification drives both the rate limiter's budgets and what happens when Redis cannot
answer (D9): read, chat and sign-in stay available (fail open, logged); upload, workflow
submission and other state-changing writes are refused (fail closed).
"""

from dataclasses import dataclass
from enum import StrEnum

from nexusai.core.constants import API_V1_PREFIX


class RouteClass(StrEnum):
    AUTH = "auth"  # unauthenticated sign-in endpoints; keyed by client address
    READ = "read"
    CHAT = "chat"
    AGENT_RUN = "agent_run"
    UPLOAD = "upload"
    WRITE = "write"


@dataclass(frozen=True)
class Budget:
    """Requests allowed per window, for one user and for the whole organization."""

    per_user: int
    per_org: int
    window_seconds: int = 60


BUDGETS: dict[RouteClass, Budget] = {
    RouteClass.AUTH: Budget(per_user=20, per_org=20),  # per client address; no org yet
    RouteClass.READ: Budget(per_user=120, per_org=1200),
    RouteClass.CHAT: Budget(per_user=20, per_org=200),
    RouteClass.AGENT_RUN: Budget(per_user=10, per_org=100),
    RouteClass.UPLOAD: Budget(per_user=10, per_org=60),
    RouteClass.WRITE: Budget(per_user=30, per_org=300),
}

FAILS_CLOSED = frozenset({RouteClass.AGENT_RUN, RouteClass.UPLOAD, RouteClass.WRITE})

_AUTH_PATHS = {"/auth/register", "/auth/token", "/auth/refresh"}
_CHAT_PATHS = {"/answers", "/answers/stream"}
_UPLOAD_PATHS = {"/documents", "/documents/{document_id}/versions"}


def classify(method: str, route_path: str) -> RouteClass:
    """`route_path` is the route template (e.g. /api/v1/documents/{document_id}), not the URL,
    so ids in the URL never create new classes or keys."""
    path = route_path.removeprefix(API_V1_PREFIX)
    if path in _AUTH_PATHS:
        return RouteClass.AUTH
    if method in ("GET", "HEAD", "OPTIONS"):
        return RouteClass.READ
    if path in _CHAT_PATHS:
        return RouteClass.CHAT
    if path in ("/agent/runs", "/agent/runs/with-receipt"):
        return RouteClass.AGENT_RUN
    if path in _UPLOAD_PATHS:
        return RouteClass.UPLOAD
    return RouteClass.WRITE
