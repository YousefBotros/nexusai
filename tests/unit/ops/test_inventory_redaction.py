"""Redaction: no connection secret may appear in any serialized report, error, or scrubbed text.

The connection string carries a password AND a separate sensitive query parameter (a token), plus a
username and a host. Each one is checked independently, so the test cannot pass merely because one
value happens to appear twice.
"""

from __future__ import annotations

import asyncio
import json

from nexusai.core.config import Environment, Settings
from nexusai.ops.retrieval_inventory import collect_postgres, run, scrub

PASSWORD = "S3cr3t-pw-do-not-leak"
TOKEN = "another-secret-value"
USERNAME = "adminuser"
HOST = "127.0.0.1"
URL = (
    f"postgresql+asyncpg://{USERNAME}:{PASSWORD}@{HOST}:1/nexus_nope?sslmode=require&token={TOKEN}"
)
FORBIDDEN = [PASSWORD, TOKEN, USERNAME, HOST, URL, "token=", "password="]


def _assert_clean(serialized: str) -> None:
    for secret in FORBIDDEN:
        assert secret not in serialized, f"{secret!r} leaked"


def test_scrub_removes_every_connection_secret_from_text() -> None:
    text = f"could not connect to {URL}: user {USERNAME} at {HOST} key {TOKEN} pw {PASSWORD}"
    cleaned = scrub(text, URL)
    _assert_clean(cleaned)
    assert "could not connect" in cleaned  # the message itself survives


def test_the_token_is_removed_even_though_it_is_not_the_password() -> None:
    cleaned = scrub(f"rejected token={TOKEN}", URL)
    assert (
        TOKEN not in cleaned
        and PASSWORD not in cleaned
        or PASSWORD not in f"rejected token={TOKEN}"
    )
    assert TOKEN not in cleaned


def test_an_unreachable_database_error_exposes_no_connection_secret() -> None:
    result = asyncio.run(collect_postgres(URL, timeout_s=2))
    assert result["connection"]["status"] == "unavailable"
    _assert_clean(json.dumps(result))


def test_the_serialized_report_exposes_no_connection_secret(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    settings = Settings(
        _env_file=None,
        app_env=Environment.TEST,
        database_url=URL,
        jwt_secret_key="test-secret-key-0123456789-0123456789",
    )
    report = run(
        settings,
        qdrant_url="http://127.0.0.1:1",
        qdrant_timeout=1.0,
        skip_qdrant=False,
        skip_postgres=False,
        known=["nexusai_documents"],
        pg_timeout=2.0,
    )
    _assert_clean(json.dumps(report))
    assert report["postgres"]["connection"]["status"] == "unavailable"
    assert report["qdrant"]["known_collections"]["nexusai_documents"]["status"] == "unknown"


def test_an_error_that_echoes_every_secret_is_scrubbed_before_it_is_reported(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The real driver may not echo the token. This forces the worst case: the failure message
    contains the full URL, the password, the token, the username and the host."""
    from nexusai.ops import retrieval_inventory

    def failing_engine(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise ValueError(f"cannot use {URL} as {USERNAME}@{HOST} with token {TOKEN} and {PASSWORD}")

    monkeypatch.setattr(retrieval_inventory, "create_async_engine", failing_engine)
    result = asyncio.run(collect_postgres(URL, timeout_s=2))
    assert result["connection"]["status"] == "unavailable"
    _assert_clean(json.dumps(result))
    assert (
        "cannot use" in result["connection"]["detail"]
    )  # the message survives, the secrets do not


def test_the_driver_name_survives_when_the_username_is_postgres() -> None:
    # Boundary-aware scrubbing: 'postgres' inside 'postgresql' is not the username.
    url = f"postgresql+asyncpg://postgres:{PASSWORD}@{HOST}:1/nexus_nope"
    result = asyncio.run(collect_postgres(url, timeout_s=2))
    assert PASSWORD not in json.dumps(result)
    assert result["connection"]["data"]["driver"] == "postgresql+asyncpg"


def test_connection_metadata_is_limited_to_safe_fields() -> None:
    import inspect

    from nexusai.ops import retrieval_inventory

    source = inspect.getsource(retrieval_inventory.collect_postgres)
    assert "server_version" in source and '"database": url.database' in source
    assert '"username"' not in source and '"password"' not in source and '"host"' not in source
