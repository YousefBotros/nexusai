"""Live Qdrant inventory: runs when the server answers over HTTP, otherwise skips as UNVERIFIED.

Reachability is decided by the transport, not the status code:
  * a connection failure or timeout means unreachable, and the test skips with an UNVERIFIED reason;
  * any HTTP response means reachable, even 401, 403 or another error status.

An authentication or API error therefore fails the inventory assertions. It never skips.

Every operation here is a read through ReadOnlyQdrant. Nothing is created, changed or deleted.
These tests never claim that live retrieval or hybrid behaviour was revalidated.
"""

from __future__ import annotations

import httpx
import pytest

from nexusai.core.config import Settings
from nexusai.ops.qdrant_readonly import ReadOnlyQdrant
from nexusai.ops.retrieval_inventory import collect_qdrant

UNVERIFIED_REASON = (
    "UNVERIFIED: Qdrant is not reachable at the configured URL; live inventory not run"
)


def _reachable(settings: Settings) -> bool:
    """True when the server answers over HTTP with any status. False only on transport failure."""
    headers = {"api-key": settings.qdrant_api_key} if settings.qdrant_api_key else {}
    try:
        httpx.get(f"{settings.qdrant_url}/readyz", headers=headers, timeout=2.0)
    except httpx.TransportError:  # connection refused, DNS failure, timeout, reset
        return False
    return True


def _skip_if_unreachable(settings: Settings) -> None:
    if not _reachable(settings):
        pytest.skip(UNVERIFIED_REASON)


def test_live_inventory_describes_a_reachable_server(settings: Settings) -> None:
    _skip_if_unreachable(settings)
    client = ReadOnlyQdrant(settings.qdrant_url, api_key=settings.qdrant_api_key, timeout_s=5.0)
    try:
        result = collect_qdrant(client, known=[settings.qdrant_collection])
    finally:
        client.close()
    # An authentication or API error must fail here, not skip above.
    assert result["reachable"]["status"] == "verified", result["reachable"]
    assert result["known_collections"][settings.qdrant_collection]["status"] in {
        "present",
        "not_found",
    }


def test_live_inventory_reports_unknown_when_the_server_is_down(settings: Settings) -> None:
    if _reachable(settings):
        pytest.skip("Qdrant is reachable; the unreachable-path test does not apply")
    client = ReadOnlyQdrant(settings.qdrant_url, timeout_s=2.0)
    try:
        result = collect_qdrant(client, known=[settings.qdrant_collection])
    finally:
        client.close()
    assert result["reachable"]["status"] == "unavailable"
    assert result["known_collections"][settings.qdrant_collection]["status"] == "unknown"
