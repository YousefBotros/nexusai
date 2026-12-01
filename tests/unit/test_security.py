import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from nexusai.core.config import Settings
from nexusai.core.exceptions import AuthenticationError
from nexusai.security.jwt import create_access_token, decode_access_token
from nexusai.security.passwords import hash_password, verify_password, verify_password_async


def test_password_round_trip() -> None:
    h = hash_password("s3cret-pass-word")
    assert h != "s3cret-pass-word"
    assert verify_password(h, "s3cret-pass-word")
    assert not verify_password(h, "wrong")
    assert not verify_password("not-a-hash", "anything")


async def test_verify_with_no_hash_is_false() -> None:
    assert await verify_password_async(None, "anything") is False


def test_jwt_round_trip(settings: Settings) -> None:
    uid, oid = uuid.uuid4(), uuid.uuid4()
    token, expires_in = create_access_token(settings, user_id=uid, org_id=oid, roles=["manager"])
    claims = decode_access_token(settings, token)
    assert (claims.user_id, claims.org_id, claims.roles) == (uid, oid, ("manager",))
    assert expires_in == settings.jwt_access_ttl_minutes * 60


def test_expired_token_rejected(settings: Settings) -> None:
    expired = settings.model_copy(update={"jwt_access_ttl_minutes": -1})
    token, _ = create_access_token(expired, user_id=uuid.uuid4(), org_id=uuid.uuid4(), roles=[])
    with pytest.raises(AuthenticationError):
        decode_access_token(settings, token)


def test_wrong_secret_rejected(settings: Settings) -> None:
    other = settings.model_copy(update={"jwt_secret_key": "a-different-secret-0123456789-abcdef"})
    token, _ = create_access_token(other, user_id=uuid.uuid4(), org_id=uuid.uuid4(), roles=[])
    with pytest.raises(AuthenticationError):
        decode_access_token(settings, token)


def test_alg_none_rejected(settings: Settings) -> None:
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "iss": settings.jwt_issuer,
            "sub": str(uuid.uuid4()),
            "org_id": str(uuid.uuid4()),
            "iat": now,
            "exp": now + timedelta(minutes=5),
        },
        key="",
        algorithm="none",
    )
    with pytest.raises(AuthenticationError):
        decode_access_token(settings, token)


def test_missing_org_claim_rejected(settings: Settings) -> None:
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "iss": settings.jwt_issuer,
            "sub": str(uuid.uuid4()),
            "iat": now,
            "exp": now + timedelta(minutes=5),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(AuthenticationError):
        decode_access_token(settings, token)


def test_garbage_rejected(settings: Settings) -> None:
    with pytest.raises(AuthenticationError):
        decode_access_token(settings, "not.a.jwt")
