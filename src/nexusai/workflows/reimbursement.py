"""The reimbursement state machine (P6-02).

    draft -> validated -> pending_approval -> approved -> submitted -> completed
                                    \\-> rejected        \\-> submission_retrying <-> failed

The graph below is the whole truth: `transition` refuses anything else. Each change is a
compare-and-set on the current status, so two workers (or a worker and a person) racing on the
same request cannot both move it, and the losing side sees `StaleTransitionError` instead of
silently doing the step twice. That is what keeps an approved request from being submitted twice.
Every change writes one audit row with the actor (None for the system) and a short reason code.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from nexusai.core.exceptions import ConflictError
from nexusai.db.models.reimbursement import ReimbursementRequest
from nexusai.db.models.reimbursement import ReimbursementStatus as S
from nexusai.db.repositories.reimbursement import ReimbursementRepository
from nexusai.services.audit import audit_entry

TRANSITIONS: Mapping[S, frozenset[S]] = {
    S.DRAFT: frozenset({S.VALIDATED, S.REJECTED}),
    # Back to draft when the request is edited after validation.
    S.VALIDATED: frozenset({S.DRAFT, S.PENDING_APPROVAL, S.REJECTED}),
    # Rejected covers both a person's rejection and an expired approval.
    S.PENDING_APPROVAL: frozenset({S.APPROVED, S.REJECTED}),
    S.APPROVED: frozenset({S.SUBMITTED, S.SUBMISSION_RETRYING, S.FAILED}),
    S.SUBMISSION_RETRYING: frozenset({S.SUBMITTED, S.SUBMISSION_RETRYING, S.FAILED}),
    # Manual resume puts a failed submission back in the retry loop, with the same key.
    S.FAILED: frozenset({S.SUBMISSION_RETRYING}),
    S.SUBMITTED: frozenset({S.COMPLETED}),
    S.COMPLETED: frozenset(),
    S.REJECTED: frozenset(),
}
TERMINAL = frozenset(s for s, targets in TRANSITIONS.items() if not targets)
MAX_REASON_CHARS = 200


class IllegalTransitionError(ConflictError):
    """The graph does not allow this change."""

    code = "illegal_transition"


class StaleTransitionError(ConflictError):
    """The request moved since it was read; someone else got there first."""

    code = "stale_transition"


async def open_draft(
    repo: ReimbursementRepository,
    *,
    user_id: uuid.UUID,
    department_id: uuid.UUID | None,
    fields: Mapping[str, Any],
    run_id: uuid.UUID | None = None,
    receipt: Mapping[str, Any] | None = None,
) -> ReimbursementRequest:
    """Create a request in `draft`, with the idempotency key it will keep for its whole life."""
    request = ReimbursementRequest(
        org_id=repo.org_id,
        user_id=user_id,
        department_id=department_id,
        run_id=run_id,
        status=S.DRAFT,
        receipt=dict(receipt) if receipt is not None else None,
        validation={},
        idempotency_key=uuid.uuid4().hex,
        submission_attempts=0,
        **fields,
    )
    await repo.add(request)
    repo.add_audit(
        audit_entry(
            org_id=repo.org_id,
            actor_user_id=user_id,
            action="reimbursement.created",
            resource_type="reimbursement_request",
            resource_id=request.id,
            detail={"status": S.DRAFT.value},
        )
    )
    return request


def is_allowed(source: S, target: S) -> bool:
    return target in TRANSITIONS[source]


async def transition(
    repo: ReimbursementRepository,
    request: ReimbursementRequest,
    target: S,
    *,
    actor_user_id: uuid.UUID | None,
    reason: str,
    values: Mapping[str, Any] | None = None,
    expected_attempts: int | None = None,
) -> ReimbursementRequest:
    """Move `request` to `target`, setting `values` in the same update, and audit it.

    `expected_attempts` also guards on the attempt counter. The retry loop needs it because
    `submission_retrying -> submission_retrying` keeps the status, so the status alone cannot
    tell two workers apart.

    The caller commits. `reason` is a short code ("rules_passed", "approved", "erp_timeout"),
    never user text: it lands in the audit log.
    """
    source = S(request.status)
    if not is_allowed(source, target):
        raise IllegalTransitionError(f"A {source} request cannot become {target}.")
    if not reason or len(reason) > MAX_REASON_CHARS:
        raise ValueError("reason must be a short, non-empty code")
    changes = dict(values or {})
    moved = await repo.compare_and_set(
        request.id,
        expected=source,
        target=target,
        values=changes,
        expected_attempts=expected_attempts,
    )
    if not moved:
        raise StaleTransitionError("The request changed while this step was running.")
    await repo.refresh(request)
    repo.add_audit(
        audit_entry(
            org_id=repo.org_id,
            actor_user_id=actor_user_id,
            action="reimbursement.transition",
            resource_type="reimbursement_request",
            resource_id=request.id,
            detail={"from": source.value, "to": target.value, "reason": reason},
        )
    )
    return request
