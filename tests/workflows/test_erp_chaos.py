"""Chaos: the ERP unreachable at the socket (P9-07). The real HTTP client fails, refused or
black-holed. The claim must wait in `submission_retrying` and be submitted exactly once when the
ERP is back. With the ERP gone for good, it ends `failed` after the policy's attempts, never
retried forever and never lost.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import timedelta

import httpx
import pytest
from apps.mock_erp.app import ErpSettings
from apps.mock_erp.app import create_app as create_erp
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.db.models.reimbursement import ReimbursementStatus as S
from nexusai.integrations.erp import HttpErpClient
from nexusai.resilience import breaker, configure_breakers
from nexusai.workflows.submission import SubmissionPolicy, submit
from tests.chaos_support import FAILURES, dead_endpoint
from tests.workflows.conftest import Org
from tests.workflows.test_submission_recovery import (
    APPROVED_PATH,
    KEY,
    _records,
    _request,
    _status,
)

pytestmark = pytest.mark.chaos

TIMEOUT_S = 0.5
POLICY = SubmissionPolicy(max_attempts=3, retry_base_s=0)


class Outage(httpx.AsyncBaseTransport):
    """While `down`, requests go to the real dead socket; then to the mock ERP."""

    def __init__(self, healthy: httpx.AsyncBaseTransport) -> None:
        self.down = True
        self._dead = httpx.AsyncHTTPTransport()
        self._healthy = healthy

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await (self._dead if self.down else self._healthy).handle_async_request(request)


@pytest.fixture(params=FAILURES)
def dead_url(request: pytest.FixtureRequest) -> Iterator[str]:
    with dead_endpoint(request.param) as (host, port):
        yield f"http://{host}:{port}"


async def test_the_claim_waits_then_is_submitted_once_when_the_erp_is_back(
    session_factory: async_sessionmaker[AsyncSession], org: Org, dead_url: str
) -> None:
    erp_app = create_erp(ErpSettings(api_keys=KEY))
    outage = Outage(ASGITransport(app=erp_app))
    client = HttpErpClient(dead_url, KEY, timeout_s=TIMEOUT_S, transport=outage)
    rid = await _request(session_factory, org, APPROVED_PATH, untouched_for=timedelta(0))
    seen_while_down: list[str] = []

    async def erp_comes_back(_: float) -> None:
        seen_while_down.append(await _status(session_factory, org, rid))
        outage.down = False

    start = time.monotonic()
    result = await submit(
        session_factory,
        client,
        org_id=org.org_id,
        request_id=rid,
        policy=POLICY,
        sleep=erp_comes_back,
    )
    elapsed = time.monotonic() - start

    assert seen_while_down == [S.SUBMISSION_RETRYING]
    assert result.outcome != "failed"
    assert await _status(session_factory, org, rid) in (S.SUBMITTED, S.COMPLETED)
    async with AsyncClient(transport=ASGITransport(app=erp_app), base_url="http://erp") as raw:
        assert len(await _records(raw, rid)) == 1
    assert elapsed < 5.0


async def test_an_erp_that_stays_down_ends_failed_after_the_attempts(
    session_factory: async_sessionmaker[AsyncSession], org: Org, dead_url: str
) -> None:
    client = HttpErpClient(dead_url, KEY, timeout_s=TIMEOUT_S)
    rid = await _request(session_factory, org, APPROVED_PATH, untouched_for=timedelta(0))
    waits: list[float] = []

    async def record(delay: float) -> None:
        waits.append(delay)

    result = await submit(
        session_factory,
        client,
        org_id=org.org_id,
        request_id=rid,
        policy=POLICY,
        sleep=record,
    )

    assert result.outcome == "failed"
    assert await _status(session_factory, org, rid) == S.FAILED
    assert len(waits) == POLICY.max_attempts - 1


async def test_with_the_erp_circuit_open_the_request_is_parked_not_slept_on(
    session_factory: async_sessionmaker[AsyncSession], org: Org
) -> None:
    """submit runs inside requests (approval, resume, the agent). An open circuit can mean a
    wait of most of circuit_reset_seconds, so the claim is parked in submission_retrying for
    the recovery sweep instead of holding the caller."""
    configure_breakers(failure_threshold=1, reset_after=30)
    breaker("erp").record_failure()  # the ERP failed a moment ago: the circuit is open
    client = HttpErpClient("http://erp.invalid", KEY, timeout_s=TIMEOUT_S)
    rid = await _request(session_factory, org, APPROVED_PATH, untouched_for=timedelta(0))
    slept: list[float] = []

    async def record(delay: float) -> None:
        slept.append(delay)

    result = await submit(
        session_factory, client, org_id=org.org_id, request_id=rid, policy=POLICY, sleep=record
    )

    assert result.outcome == "deferred"
    assert slept == []
    assert await _status(session_factory, org, rid) == S.SUBMISSION_RETRYING
