"""Submitting an approved reimbursement to the ERP (P6-05). Used by the agent after approval and
by the manual resume endpoint.

Never twice:
- The idempotency key is fixed when the request is created, and every attempt (in-process
  retries, a later manual resume, a resume racing another) sends the same key. The ERP returns its
  existing record instead of creating another.
- Each attempt first claims the request in Postgres: a compare-and-set on status and attempt
  count. Of two workers, only one gets to call the ERP for a given attempt.
- Each outcome is committed before the next step, so a crash leaves an accurate status.

Outcomes: `submitted -> completed` (after the requester is notified), or `failed` when attempts
run out or the ERP rejects the request. A failed request keeps its key and can be resumed.

A worker that dies mid-submission leaves the request in `approved`, `submission_retrying` or
`submitted`. `recover_stalled` (Celery beat) picks such rows up once they have not changed for a
while and carries them on; the key and the claims make a second pass harmless.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.db.models.organization import Department
from nexusai.db.models.reimbursement import ReimbursementRequest
from nexusai.db.models.reimbursement import ReimbursementStatus as S
from nexusai.db.repositories.reimbursement import ReimbursementRepository
from nexusai.db.repositories.unscoped import StalledSubmissionLookup
from nexusai.integrations.erp import ErpClient, ErpError, ErpSubmission
from nexusai.services.audit import audit_entry
from nexusai.workflows.reimbursement import StaleTransitionError, transition

logger = logging.getLogger(__name__)

# deferred: the ERP circuit is open. The request waits in `submission_retrying` and the
# recovery sweep carries it on; nobody is kept waiting for the circuit (P9-07 review).
Outcome = Literal["completed", "failed", "superseded", "deferred"]
Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class SubmissionPolicy:
    max_attempts: int = 3
    retry_base_s: float = 1.0


@dataclass(frozen=True)
class SubmissionResult:
    outcome: Outcome
    request_id: uuid.UUID
    erp_id: str | None
    attempts: int
    last_error: str | None


def _now() -> datetime:
    return datetime.now(UTC)


async def _payload(session: AsyncSession, request: ReimbursementRequest) -> ErpSubmission:
    cost_center = None
    if request.department_id is not None:
        department = await session.get(Department, request.department_id)
        cost_center = department.name if department is not None else None
    return ErpSubmission(
        external_ref=str(request.id),
        employee_ref=str(request.user_id),
        cost_center=cost_center,
        category=request.category,
        amount=request.amount,
        currency=request.currency,
        expense_date=request.expense_date,
        description=request.description,
    )


async def submit(
    sessions: async_sessionmaker[AsyncSession],
    erp: ErpClient,
    *,
    org_id: uuid.UUID,
    request_id: uuid.UUID,
    policy: SubmissionPolicy,
    sleep: Sleep = asyncio.sleep,
    clock: Callable[[], datetime] = _now,
) -> SubmissionResult:
    """Submit an `approved` or `submission_retrying` request. Returns how it ended; `superseded`
    means another worker claimed the request first and this one stopped without calling the ERP
    again."""
    for attempt_index in range(policy.max_attempts):
        async with sessions() as session:
            repo = ReimbursementRepository(session, org_id)
            request = await repo.require(request_id)
            status, attempts = S(request.status), request.submission_attempts
            if status not in (S.APPROVED, S.SUBMISSION_RETRYING):
                return _result("superseded", request)
            # Claim this attempt. `approved` moves to `submission_retrying` only on failure, so
            # its first attempt is claimed by bumping the counter in place.
            claimed = await repo.compare_and_set(
                request.id,
                expected=status,
                target=status,
                values={"submission_attempts": attempts + 1},
                expected_attempts=attempts,
            )
            if not claimed:
                return _result("superseded", await repo.require(request_id))
            await session.commit()
            submission = await _payload(session, request)
            key = request.idempotency_key

        try:
            record = await erp.create_reimbursement(submission, idempotency_key=key)
        except ErpError as exc:
            final = not exc.retryable or attempt_index == policy.max_attempts - 1
            delay = policy.retry_base_s * (2**attempt_index)
            # An open circuit says when the ERP will be probed again (P9-01). That can be most
            # of `circuit_reset_seconds`, and `submit` runs inside requests (approval, resume,
            # the agent), so it does not wait here: the request is parked and the sweep resumes it.
            circuit_wait = getattr(exc, "retry_after", None)
            if circuit_wait:
                delay = max(delay, circuit_wait)
            result = await _record_failure(
                sessions,
                org_id,
                request_id,
                attempts + 1,
                exc,
                final=final,
                retry_at=clock() + timedelta(seconds=delay),
            )
            if result is not None:
                return result
            if circuit_wait:
                async with sessions() as session:
                    parked = await ReimbursementRepository(session, org_id).require(request_id)
                    return _result("deferred", parked)
            await sleep(delay)
            continue

        return await _record_success(sessions, org_id, request_id, attempts + 1, record.erp_id)
    raise AssertionError("unreachable: the last attempt always returns")


async def _record_failure(
    sessions: async_sessionmaker[AsyncSession],
    org_id: uuid.UUID,
    request_id: uuid.UUID,
    attempts: int,
    exc: ErpError,
    *,
    final: bool,
    retry_at: datetime,
) -> SubmissionResult | None:
    """Park the request as `failed` (returns the result) or mark it `submission_retrying`
    (returns None, the caller waits and tries again)."""
    error = str(exc)[:200] or type(exc).__name__
    logger.warning(
        "erp submission failed",
        extra={"request_id": str(request_id), "error": error, "final": final},
    )
    async with sessions() as session:
        repo = ReimbursementRepository(session, org_id)
        request = await repo.require(request_id)
        target = S.FAILED if final else S.SUBMISSION_RETRYING
        if not final:
            reason = "erp_unavailable"
        else:
            reason = "attempts_exhausted" if exc.retryable else "erp_rejected"
        try:
            await transition(
                repo,
                request,
                target,
                actor_user_id=None,
                reason=reason,
                values={"last_error": error, "next_retry_at": None if final else retry_at},
                expected_attempts=attempts,
            )
        except StaleTransitionError:
            return _result("superseded", await repo.require(request_id))
        await session.commit()
        return _result("failed", request) if final else None


async def _record_success(
    sessions: async_sessionmaker[AsyncSession],
    org_id: uuid.UUID,
    request_id: uuid.UUID,
    attempts: int,
    erp_id: str,
) -> SubmissionResult:
    async with sessions() as session:
        repo = ReimbursementRepository(session, org_id)
        request = await repo.require(request_id)
        try:
            await transition(
                repo,
                request,
                S.SUBMITTED,
                actor_user_id=None,
                reason="erp_accepted",
                values={"erp_id": erp_id, "last_error": None, "next_retry_at": None},
                expected_attempts=attempts,
            )
        except StaleTransitionError:
            return _result("superseded", await repo.require(request_id))
        await session.commit()
    return await _notify_and_complete(sessions, org_id, request_id)


async def _notify_and_complete(
    sessions: async_sessionmaker[AsyncSession], org_id: uuid.UUID, request_id: uuid.UUID
) -> SubmissionResult:
    """`submitted -> completed`. Also the recovery step for a worker that died in between."""
    async with sessions() as session:
        repo = ReimbursementRepository(session, org_id)
        request = await repo.require(request_id)
        if request.status != S.SUBMITTED:
            return _result("superseded", request)
        # Notification is not connected to a mail system yet; the audit row is the record that
        # the requester was told (the agent's reply carries the ERP id).
        session.add(
            audit_entry(
                org_id=org_id,
                actor_user_id=None,
                action="reimbursement.notified",
                resource_type="reimbursement_request",
                resource_id=request.id,
                detail={"recipient": "requester", "erp_id": request.erp_id},
            )
        )
        try:
            await transition(
                repo, request, S.COMPLETED, actor_user_id=None, reason="requester_notified"
            )
        except StaleTransitionError:
            return _result("superseded", await repo.require(request_id))
        await session.commit()
        return _result("completed", request)


async def recover_stalled(
    sessions: async_sessionmaker[AsyncSession],
    erp: ErpClient,
    *,
    policy: SubmissionPolicy,
    stalled_after: timedelta,
    limit: int = 50,
    sleep: Sleep = asyncio.sleep,
    clock: Callable[[], datetime] = _now,
) -> list[SubmissionResult]:
    """Carry on submissions whose worker died: rows in `approved`, `submission_retrying` or
    `submitted` untouched for `stalled_after`. A row still being worked on is safe too: the
    compare-and-set lets only one worker claim each attempt, and the ERP replays the same key."""
    async with sessions() as session:
        due = await StalledSubmissionLookup(session).due(clock() - stalled_after, limit=limit)
    results = []
    for org_id, request_id, status in due:
        logger.warning(
            "recovering stalled submission",
            extra={"request_id": str(request_id), "status": str(status)},
        )
        if status == S.SUBMITTED:
            results.append(await _notify_and_complete(sessions, org_id, request_id))
        else:
            results.append(
                await submit(
                    sessions,
                    erp,
                    org_id=org_id,
                    request_id=request_id,
                    policy=policy,
                    sleep=sleep,
                    clock=clock,
                )
            )
    return results


def _result(outcome: Outcome, request: ReimbursementRequest) -> SubmissionResult:
    return SubmissionResult(
        outcome=outcome,
        request_id=request.id,
        erp_id=request.erp_id,
        attempts=request.submission_attempts,
        last_error=request.last_error,
    )


async def resume(
    sessions: async_sessionmaker[AsyncSession],
    erp: ErpClient,
    *,
    org_id: uuid.UUID,
    request_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    policy: SubmissionPolicy,
    sleep: Sleep = asyncio.sleep,
) -> SubmissionResult:
    """Manual resume of a `failed` submission: back into the retry loop with the same key.
    Raises IllegalTransitionError (409) unless the request is `failed`."""
    async with sessions() as session:
        repo = ReimbursementRepository(session, org_id)
        request = await repo.require(request_id)
        await transition(
            repo,
            request,
            S.SUBMISSION_RETRYING,
            actor_user_id=actor_user_id,
            reason="manual_resume",
            values={"next_retry_at": None},
        )
        await session.commit()
    return await submit(
        sessions, erp, org_id=org_id, request_id=request_id, policy=policy, sleep=sleep
    )
