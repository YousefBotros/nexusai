import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from nexusai.core.config import Settings
from nexusai.core.exceptions import AuthenticationError


@dataclass(frozen=True)
class TokenClaims:
    user_id: uuid.UUID
    org_id: uuid.UUID
    roles: tuple[str, ...]
    jti: str
    expires_at: datetime


@dataclass(frozen=True)
class AccessToken:
    token: str
    jti: str
    expires_at: datetime
    expires_in: int


def create_access_token(
    settings: Settings,
    *,
    user_id: uuid.UUID,
    org_id: uuid.UUID,
    roles: list[str],
    now: datetime | None = None,
) -> AccessToken:
    now = now or datetime.now(UTC)
    ttl = timedelta(minutes=settings.jwt_access_ttl_minutes)
    jti = uuid.uuid4().hex
    payload: dict[str, Any] = {
        "iss": settings.jwt_issuer,
        "sub": str(user_id),
        "org_id": str(org_id),
        "roles": sorted(roles),
        "iat": now,
        "exp": now + ttl,
        "jti": jti,
    }
    token = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    return AccessToken(
        token=token, jti=jti, expires_at=now + ttl, expires_in=int(ttl.total_seconds())
    )


def new_refresh_token() -> str:
    """An opaque, unguessable refresh token. Not a JWT: it means nothing without its DB row."""
    return secrets.token_urlsafe(32)


def hash_refresh_token(token: str) -> str:
    # A fast hash is enough: the token has 256 bits of entropy, so it cannot be brute-forced.
    return hashlib.sha256(token.encode()).hexdigest()


def decode_access_token(settings: Settings, token: str) -> TokenClaims:
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],  # pinned: never trust the token's alg header
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub", "iss", "jti"]},
        )
        return TokenClaims(
            user_id=uuid.UUID(payload["sub"]),
            org_id=uuid.UUID(payload["org_id"]),
            roles=tuple(str(r) for r in payload.get("roles", [])),
            jti=str(payload["jti"]),
            expires_at=datetime.fromtimestamp(int(payload["exp"]), UTC),
        )
    except (jwt.PyJWTError, KeyError, ValueError, TypeError) as exc:
        raise AuthenticationError("Invalid or expired token") from exc
