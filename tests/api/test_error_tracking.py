"""P8-05: Sentry starts only with a DSN, and what it would send carries no secrets or PII.

A capturing transport stands in for the network: nothing leaves the process.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest
import sentry_sdk
from httpx import ASGITransport, AsyncClient
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sqlalchemy.ext.asyncio import AsyncEngine

from nexusai.api.app import create_app
from nexusai.core.config import Settings
from nexusai.observability.errors import init_error_tracking

DSN = "https://public@sentry.example.invalid/1"


class Captured(Transport):
    def __init__(self, options: Any = None) -> None:
        super().__init__(options)
        self.events: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        for item in envelope.items:
            if item.type == "event" and item.payload.json is not None:
                self.events.append(item.payload.json)


@pytest.fixture
def captured() -> Iterator[Captured]:
    transport = Captured()
    try:
        yield transport
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.init()  # back to the inactive client for the rest of the suite


def test_without_a_dsn_nothing_is_started(settings: Settings) -> None:
    assert init_error_tracking(settings, component="api") is False
    assert not sentry_sdk.get_client().is_active()


async def test_an_unhandled_error_is_reported_without_secrets_or_personal_data(
    settings: Settings, engine: AsyncEngine, captured: Captured
) -> None:
    cfg = settings.model_copy(update={"sentry_dsn": DSN, "sentry_release": "nexusai@abc123"})
    assert init_error_tracking(cfg, component="api", transport=captured) is True
    app = create_app(settings, engine=engine, readiness_checks={})

    @app.post("/boom")
    async def boom() -> None:
        raise RuntimeError(
            "cannot reach postgresql://nexus:hunter22@db/app for eve@acme.example.com"
        )

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as c:
        resp = await c.post(
            "/boom?email=eve@acme.example.com",
            json={"question": "my card is 4111 1111 1111 1111"},
            headers={"Authorization": "Bearer secret-token-value", "Cookie": "session=abc"},
        )
    assert resp.status_code == 500
    sentry_sdk.flush()

    [event] = captured.events
    sent = repr(event)
    for leaked in ("hunter22", "eve@acme.example.com", "secret-token-value", "session=abc"):
        assert leaked not in sent
    # The card in any spacing. Not a bare "4111": the event's random ids and timestamps contain
    # that by chance about once in 200 runs, which made this test flaky.
    assert not re.search(r"4111[\s-]*1111[\s-]*1111[\s-]*1111", sent)
    assert "RuntimeError" in sent  # the error itself is still useful
    assert (event["environment"], event["release"]) == ("test", "nexusai@abc123")
    assert event["tags"]["component"] == "api"
    assert event["tags"]["request_id"] == resp.headers["X-Request-ID"]
    assert "user" not in event
