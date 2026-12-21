"""P6-02: the reimbursement state machine."""

from __future__ import annotations

import itertools

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.db.models.audit import AuditLog
from nexusai.db.models.reimbursement import ReimbursementRequest
from nexusai.db.models.reimbursement import ReimbursementStatus as S
from nexusai.db.repositories.reimbursement import ReimbursementRepository
from nexusai.workflows.reimbursement import (
    TERMINAL,
    TRANSITIONS,
    IllegalTransitionError,
    StaleTransitionError,
    open_draft,
    transition,
)
from tests.workflows.conftest import EXPENSE, Org

HAPPY_PATH = [S.VALIDATED, S.PENDING_APPROVAL, S.APPROVED, S.SUBMITTED, S.COMPLETED]
# Shortest way to reach each status from draft, used to test every edge from a real row.
ROUTE: dict[S, list[S]] = {
    S.DRAFT: [],
    S.VALIDATED: [S.VALIDATED],
    S.PENDING_APPROVAL: [S.VALIDATED, S.PENDING_APPROVAL],
    S.APPROVED: [S.VALIDATED, S.PENDING_APPROVAL, S.APPROVED],
    S.SUBMITTED: [S.VALIDATED, S.PENDING_APPROVAL, S.APPROVED, S.SUBMITTED],
    S.COMPLETED: HAPPY_PATH,
    S.REJECTED: [S.REJECTED],
    S.SUBMISSION_RETRYING: [S.VALIDATED, S.PENDING_APPROVAL, S.APPROVED, S.SUBMISSION_RETRYING],
    S.FAILED: [S.VALIDATED, S.PENDING_APPROVAL, S.APPROVED, S.FAILED],
}


async def _draft(
    session: AsyncSession, org: Org
) -> tuple[ReimbursementRepository, ReimbursementRequest]:
    repo = ReimbursementRepository(session, org.org_id)
    request = await open_draft(
        repo, user_id=org.employee, department_id=org.finance, fields=EXPENSE
    )
    return repo, request


async def _walk(
    repo: ReimbursementRepository, request: ReimbursementRequest, path: list[S]
) -> None:
    for target in path:
        await transition(repo, request, target, actor_user_id=None, reason="test")


def test_every_status_has_an_entry_and_terminal_ones_lead_nowhere() -> None:
    assert set(TRANSITIONS) == set(S)
    assert {S.COMPLETED, S.REJECTED} == TERMINAL


def test_nothing_reaches_submitted_without_passing_through_approved() -> None:
    reach_submitted = {s for s, targets in TRANSITIONS.items() if S.SUBMITTED in targets}

    assert reach_submitted == {S.APPROVED, S.SUBMISSION_RETRYING}
    assert {s for s, t in TRANSITIONS.items() if S.SUBMISSION_RETRYING in t} == {
        S.APPROVED,
        S.SUBMISSION_RETRYING,
        S.FAILED,
    }
    assert {s for s, t in TRANSITIONS.items() if S.FAILED in t} == {
        S.APPROVED,
        S.SUBMISSION_RETRYING,
    }


async def test_a_new_request_is_a_draft_with_its_own_idempotency_key(
    session: AsyncSession, org: Org
) -> None:
    _, first = await _draft(session, org)
    _, second = await _draft(session, org)

    assert first.status == S.DRAFT
    assert first.idempotency_key and first.idempotency_key != second.idempotency_key


async def test_the_happy_path_reaches_completed(session: AsyncSession, org: Org) -> None:
    repo, request = await _draft(session, org)

    await _walk(repo, request, HAPPY_PATH)

    assert request.status == S.COMPLETED


@pytest.mark.parametrize(
    ("source", "target"),
    [(s, t) for s, t in itertools.product(S, S) if t not in TRANSITIONS[s]],
    ids=lambda v: str(v),
)
async def test_an_illegal_transition_raises_and_changes_nothing(
    session: AsyncSession, org: Org, source: S, target: S
) -> None:
    repo, request = await _draft(session, org)
    await _walk(repo, request, ROUTE[source])

    with pytest.raises(IllegalTransitionError):
        await transition(repo, request, target, actor_user_id=None, reason="test")

    assert request.status == source


@pytest.mark.parametrize(
    ("source", "target"),
    [(s, t) for s in S for t in TRANSITIONS[s]],
    ids=lambda v: str(v),
)
async def test_every_allowed_transition_works_from_a_real_row(
    session: AsyncSession, org: Org, source: S, target: S
) -> None:
    repo, request = await _draft(session, org)
    await _walk(repo, request, ROUTE[source])

    await transition(repo, request, target, actor_user_id=None, reason="test")

    assert request.status == target


async def test_every_transition_is_audited_with_actor_and_reason(
    session: AsyncSession, org: Org
) -> None:
    repo, request = await _draft(session, org)
    await transition(repo, request, S.VALIDATED, actor_user_id=None, reason="rules_passed")
    await transition(
        repo, request, S.PENDING_APPROVAL, actor_user_id=org.employee, reason="submitted"
    )
    await transition(repo, request, S.APPROVED, actor_user_id=org.manager, reason="approved")
    await session.commit()

    rows = (
        await session.scalars(
            select(AuditLog)
            .where(AuditLog.action == "reimbursement.transition")
            .order_by(AuditLog.created_at)
        )
    ).all()
    assert [(r.actor_user_id, r.detail) for r in rows] == [
        (None, {"from": "draft", "to": "validated", "reason": "rules_passed"}),
        (org.employee, {"from": "validated", "to": "pending_approval", "reason": "submitted"}),
        (org.manager, {"from": "pending_approval", "to": "approved", "reason": "approved"}),
    ]
    assert {r.resource_id for r in rows} == {str(request.id)}


async def test_values_are_written_in_the_same_update(session: AsyncSession, org: Org) -> None:
    repo, request = await _draft(session, org)
    await _walk(repo, request, ROUTE[S.APPROVED])

    await transition(
        repo,
        request,
        S.SUBMITTED,
        actor_user_id=None,
        reason="erp_accepted",
        values={"erp_id": "ERP-1", "submission_attempts": 1},
    )

    assert (request.erp_id, request.submission_attempts) == ("ERP-1", 1)


async def test_a_racing_second_worker_loses_and_cannot_submit_twice(
    session_factory: async_sessionmaker[AsyncSession], org: Org
) -> None:
    async with session_factory() as session:
        repo, request = await _draft(session, org)
        await _walk(repo, request, ROUTE[S.APPROVED])
        await session.commit()
        request_id = request.id

    async with session_factory() as a, session_factory() as b:
        repo_a, repo_b = (
            ReimbursementRepository(a, org.org_id),
            ReimbursementRepository(b, org.org_id),
        )
        seen_a, seen_b = await repo_a.require(request_id), await repo_b.require(request_id)
        await transition(repo_a, seen_a, S.SUBMITTED, actor_user_id=None, reason="erp_accepted")
        await a.commit()

        with pytest.raises(StaleTransitionError):
            await transition(repo_b, seen_b, S.SUBMITTED, actor_user_id=None, reason="erp_accepted")


async def test_another_org_cannot_move_the_request(session: AsyncSession, org: Org) -> None:
    _, request = await _draft(session, org)
    foreign = ReimbursementRepository(session, org.other_org)

    with pytest.raises(StaleTransitionError):
        await transition(foreign, request, S.VALIDATED, actor_user_id=None, reason="test")


async def test_a_reason_must_be_a_short_code(session: AsyncSession, org: Org) -> None:
    repo, request = await _draft(session, org)

    with pytest.raises(ValueError):
        await transition(repo, request, S.VALIDATED, actor_user_id=None, reason="x" * 201)
