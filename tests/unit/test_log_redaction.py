"""P8-01: secrets and PII never reach the log output, and ids survive."""

from __future__ import annotations

import json
import logging
import sys

import pytest

from nexusai.core.logging import JsonFormatter, configure_logging
from nexusai.observability.redaction import RedactionFilter, redact_text


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("connect postgresql+asyncpg://nexus:s3cr3t-pw@db:5432/app failed", "s3cr3t-pw"),
        ("Authorization: Bearer abcdefghijklmnop", "abcdefghijklmnop"),
        ("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJlX3Rlc3Q", "eyJhbGci"),
        ("gemini key AIzaSyA1234567890abcdefghijklmnopqrstu", "AIzaSyA123"),
        ("jina key jina_abcdef0123456789abcd", "jina_abcdef"),
        ("password=hunter22 and more", "hunter22"),
        ('{"api_key": "k-123456"}', "k-123456"),
        ("from bob.smith@acme.example.com", "bob.smith@acme.example.com"),
        ("card 4111 1111 1111 1111 declined", "4111 1111 1111 1111"),
    ],
)
def test_secrets_and_pii_are_redacted(text: str, secret: str) -> None:
    assert secret not in redact_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "run 7c9e6679-7425-40de-944b-e07fc1f90ae7 finished in 1234 ms",
        "at 2026-12-21T10:20:33.123456+00:00 on 127.0.0.1:6379",
        "invalid token: expired",
    ],
)
def test_ids_timestamps_and_prose_are_kept(text: str) -> None:
    assert redact_text(text) == text


def _emit(record: logging.LogRecord) -> dict[str, object]:
    RedactionFilter().filter(record)
    return json.loads(JsonFormatter().format(record))  # type: ignore[no-any-return]


def test_arguments_extras_and_tracebacks_are_redacted() -> None:
    try:
        raise RuntimeError("cannot reach redis://:topsecret@cache:6379")
    except RuntimeError:
        record = logging.LogRecord(
            "t",
            logging.ERROR,
            __file__,
            1,
            "login failed for %s",
            ("eve@acme.example.com",),
            sys.exc_info(),
        )
    record.__dict__["detail"] = "password=letmein1"

    out = json.dumps(_emit(record))

    for leaked in ("eve@acme.example.com", "letmein1", "topsecret"):
        assert leaked not in out
    assert "RuntimeError" in out  # the type stays: that is what the logs are for


def test_the_application_handler_redacts(capsys: pytest.CaptureFixture[str]) -> None:
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    try:
        configure_logging("INFO", json_logs=True)
        logging.getLogger("t").info("key AIzaSyA1234567890abcdefghijklmnopqrstu")
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
    assert "AIzaSyA123" not in capsys.readouterr().out
