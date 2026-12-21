"""P6-05 review: a worker that dies mid-submission leaves the request in flight; the recovery
sweep carries it on, against the real mock ERP over HTTP, without a second ERP record."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from apps.mock_erp.app import ErpSettings
from apps.mock_erp.app import create_app as create_erp
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.db.models.reimbursement import ReimbursementRequest
from nexusai.db.models.reimbursement import ReimbursementStatus as S
from nexusai.db.repositories.reimbursement import ReimbursementRepository
from nexusai.integrations.erp import ErpSubmission, HttpErpClient
from nexusai.workflows.reimbursement import open_draft, transition
from nexusai.workflows.submission import SubmissionPolicy, recover_stalled
from tests.workflows.conftest import EXPENSE, Org

KEY = "erp-key"
NOW = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
APPROVED_PATH = [S.VALIDATED, S.PENDING_APPROVAL, S.APPROVED]
POLICY = SubmissionPolicy(max_attempts=3, retry_base_s=0)


async def _no_sleep(_: float) -> None:
    return None


@pytest.fixture
async def erp() -> AsyncIterator[tuple[HttpErpClient, AsyncClient]]:
    app = create_erp(ErpSettings(api_keys=KEY))
    client = HttpErpClient("http://erp", KEY, transport=ASGITransport(app=app))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://erp") as raw:
        yield client, raw


async def _request(
    factory: async_sessionmaker[AsyncSession],
    org: Org,
    path: list[S],
    *,
    untouched_for: timedelta,
    attempts: int = 0,
    erp_id: str | None = None,
) -> uuid.UUID:
    async with factory() as s:
        repo = ReimbursementRepository(s, org.org_id)
        request = await open_draft(
            repo, user_id=org.employee, department_id=org.finance, fields=EXPENSE
        )
        for target in path:
            await transition(repo, request, target, actor_user_id=None, reason="test")
        await s.execute(
            update(ReimbursementRequest)
            .where(ReimbursementRequest.id == request.id)
            .values(
                submission_attempts=attempts,
                erp_id=erp_id,
                updated_at=NOW - untouched_for,
            )
        )
        await s.commit()
        return request.id


async def _status(factory: async_sessionmaker[AsyncSession], org: Org, rid: uuid.UUID) -> str:
    async with factory() as s:
        return str((await ReimbursementRepository(s, org.org_id).require(rid)).status)


async def _records(raw: AsyncClient, rid: uuid.UUID) -> list[dict[str, object]]:
    resp = await raw.get(
        "/reimbursements", params={"external_ref": str(rid)}, headers={"X-API-Key": KEY}
    )
    records: list[dict[str, object]] = resp.json()
    return records


async def _sweep(
    factory: async_sessionmaker[AsyncSession], client: HttpErpClient
) -> list[uuid.UUID]:
    results = await recover_stalled(
        factory,
        client,
        policy=POLICY,
        stalled_after=timedelta(minutes=10),
        sleep=_no_sleep,
        clock=lambda: NOW,
    )
    return [r.request_id for r in results]


async def test_an_approved_request_whose_worker_died_is_submitted(
    session_factory: async_sessionmaker[AsyncSession],
    org: Org,
    erp: tuple[HttpErpClient, AsyncClient],
) -> None:
    client, raw = erp
    rid = await _request(session_factory, org, APPROVED_PATH, untouched_for=timedelta(hours=1))

    swept = await _sweep(session_factory, client)

    assert swept == [rid]
    assert await _status(session_factory, org, rid) == S.COMPLETED
    assert len(await _records(raw, rid)) == 1


async def test_a_worker_that_died_after_the_erp_accepted_does_not_create_a_second_record(
    session_factory: async_sessionmaker[AsyncSession],
    org: Org,
    erp: tuple[HttpErpClient, AsyncClient],
) -> None:
    client, raw = erp
    # The attempt was claimed and the ERP stored the record, then the worker died.
    rid = await _request(
        session_factory, org, APPROVED_PATH, untouched_for=timedelta(hours=1), attempts=1
    )
    async with session_factory() as s:
        request = await ReimbursementRepository(s, org.org_id).require(rid)
        key = request.idempotency_key
        submission = ErpSubmission(
            external_ref=str(rid),
            employee_ref=str(request.user_id),
            cost_center="Finance",
            category=request.category,
            amount=request.amount,
            currency=request.currency,
            expense_date=request.expense_date,
            description=request.description,
        )
    first = await client.create_reimbursement(submission, idempotency_key=key)

    await _sweep(session_factory, client)

    async with session_factory() as s:
        done = await ReimbursementRepository(s, org.org_id).require(rid)
    assert done.status == S.COMPLETED
    assert done.erp_id == first.erp_id
    assert len(await _records(raw, rid)) == 1


async def test_a_submitted_request_whose_worker_died_is_completed_without_an_erp_call(
    session_factory: async_sessionmaker[AsyncSession],
    org: Org,
    erp: tuple[HttpErpClient, AsyncClient],
) -> None:
    client, raw = erp
    rid = await _request(
        session_factory,
        org,
        [*APPROVED_PATH, S.SUBMITTED],
        untouched_for=timedelta(hours=1),
        attempts=1,
        erp_id="ERP-1",
    )

    await _sweep(session_factory, client)

    assert await _status(session_factory, org, rid) == S.COMPLETED
    assert await _records(raw, rid) == []


async def test_a_request_still_being_worked_on_is_left_alone(
    session_factory: async_sessionmaker[AsyncSession],
    org: Org,
    erp: tuple[HttpErpClient, AsyncClient],
) -> None:
    client, raw = erp
    rid = await _request(session_factory, org, APPROVED_PATH, untouched_for=timedelta(minutes=1))

    swept = await _sweep(session_factory, client)

    assert swept == []
    assert await _status(session_factory, org, rid) == S.APPROVED
    assert await _records(raw, rid) == []


async def test_failed_and_finished_requests_are_not_swept(
    session_factory: async_sessionmaker[AsyncSession],
    org: Org,
    erp: tuple[HttpErpClient, AsyncClient],
) -> None:
    client, _ = erp
    old = timedelta(hours=1)
    await _request(session_factory, org, [*APPROVED_PATH, S.FAILED], untouched_for=old)
    await _request(session_factory, org, [S.REJECTED], untouched_for=old)
    await _request(session_factory, org, [S.VALIDATED, S.PENDING_APPROVAL], untouched_for=old)

    assert await _sweep(session_factory, client) == []


def test_the_recovery_sweep_is_scheduled() -> None:
    import nexusai.workers.tasks  # noqa: F401  (registers the tasks, as the worker does)
    from nexusai.workers.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["recover-stalled-submissions"]

    assert entry["task"] == "nexusai.recover_stalled_submissions"
    assert "nexusai.recover_stalled_submissions" in celery_app.tasks
