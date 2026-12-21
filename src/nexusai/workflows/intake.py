"""From an employee's message to a reimbursement waiting for approval (P6-05).

    extract (model, grounded) -> rules (code) -> draft -> validated -> pending_approval

The model's only contribution is the extracted fields, each validated on its own (P6-03). The
rules decide whether the claim may go ahead and who must approve it (P6-04). Every reply is a
fixed template filled with validated values, never model text.

`check` mode runs the same extraction and rules and reports the outcome without storing a draft.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.db.models.organization import Organization
from nexusai.db.models.reimbursement import ReimbursementRequest
from nexusai.db.models.reimbursement import ReimbursementStatus as S
from nexusai.db.models.user import User
from nexusai.db.repositories.reimbursement import ReimbursementRepository
from nexusai.integrations.erp import ErpClient
from nexusai.policies.expense import ApprovalLevel, ExpensePolicy, load_expense_policy
from nexusai.workflows.extraction import ExpenseExtractor, ExpenseRequest, ExtractionReport
from nexusai.workflows.reimbursement import open_draft, transition
from nexusai.workflows.rules import Claim, PriorClaim, RuleReport, evaluate
from nexusai.workflows.submission import SubmissionPolicy

Mode = Literal["check", "submit"]
Kind = Literal["no_policy", "incomplete", "rules_failed", "checked", "awaiting_approval"]

LEVEL_LABELS: dict[ApprovalLevel, str] = {
    "manager": "your manager",
    "head_of_department": "your head of department",
    "executive": "an executive (organization administrator)",
}
_FIELD_LABELS = {
    "category": "the expense category",
    "amount": "the amount",
    "currency": "the currency",
    "expense_date": "the date of the expense",
    "description": "a short description",
}
_ISSUE_HINTS = {
    "not_in_source": "write the amount exactly as it appears on the receipt",
    "unknown_category": "use one of the policy categories",
    "not_a_positive_number": "give the amount as a number",
    "not_a_date": "give the date as a calendar date",
    "not_a_currency_code": "give the currency as a code such as USD",
}


@dataclass(frozen=True)
class ReimbursementDeps:
    """What the agent needs for reimbursements. `extractor_for` builds an extractor that knows
    the organization's categories."""

    extractor_for: Callable[[list[str]], ExpenseExtractor]
    erp: ErpClient
    submission: SubmissionPolicy = field(default_factory=SubmissionPolicy)
    today: Callable[[], date] = date.today
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


@dataclass(frozen=True)
class IntakeResult:
    kind: Kind
    reply: str
    request_id: uuid.UUID | None = None
    # Shown to the approver: validated values from the stored request, never model text.
    approval: dict[str, Any] | None = None


def _money(amount: Decimal, currency: str) -> str:
    return f"{amount:,.2f} {currency}"


def _incomplete_reply(report: ExtractionReport, policy: ExpensePolicy) -> str:
    wanted = [_FIELD_LABELS[name] for name in report.missing]
    lines = ["I need a few more details before I can file this expense: " + ", ".join(wanted) + "."]
    for name, issue in sorted(report.issues.items()):
        hint = _ISSUE_HINTS.get(issue)
        if hint and name in report.missing:
            lines.append(f"- {_FIELD_LABELS.get(name, name)}: {hint}.")
    if "category" in report.missing:
        lines.append("Policy categories: " + "; ".join(policy.category_names()) + ".")
    return "\n".join(lines)


def _rules_reply(rules: RuleReport, *, passed_text: str) -> str:
    if not rules.passed:
        lines = [f"This claim can't be submitted under policy {rules.policy}:"]
        lines += [f"- {r.message}" for r in rules.failures]
        return "\n".join(lines)
    lines = [passed_text]
    lines += [f"- Note for the approver: {r.message}" for r in rules.warnings]
    return "\n".join(lines)


def merge_receipt(report: ExtractionReport, receipt: ExtractionReport) -> ExtractionReport:
    """Attach the receipt's facts, and fill amount, currency and date from it when the message
    left them out (they are grounded in the receipt text). The message wins where both speak:
    the rules engine then compares the claim with the receipt total."""
    if receipt.request.receipt is None:
        return report
    values = report.request.model_dump()
    for name in ("amount", "currency", "expense_date"):
        if values.get(name) is None:
            values[name] = getattr(receipt.request, name)
    values["receipt"] = receipt.request.receipt
    request = ExpenseRequest(**values)
    present = request.model_dump()
    return replace(
        report,
        request=request,
        missing=tuple(n for n in report.missing if present.get(n) is None),
        issues={k: v for k, v in report.issues.items() if present.get(k) is None},
    )


def _claim(report: ExtractionReport) -> Claim:
    req = report.request
    assert req.category and req.amount and req.currency and req.expense_date
    receipt = req.receipt
    return Claim(
        category=req.category,
        amount=req.amount,
        currency=req.currency,
        expense_date=req.expense_date,
        quantity=req.quantity,
        has_receipt=receipt is not None,
        receipt_total=receipt.total if receipt is not None else None,
    )


def approval_view(request: ReimbursementRequest) -> dict[str, Any]:
    """The approval card: what will be submitted, from the stored row."""
    validation = request.validation or {}
    return {
        "request_id": str(request.id),
        "category": request.category,
        "amount": f"{request.amount:.2f}",
        "currency": request.currency,
        "expense_date": request.expense_date.isoformat(),
        "description": request.description,
        "approval_level": validation.get("approval_level", "manager"),
        "policy": validation.get("policy"),
        "warnings": [r["message"] for r in validation.get("results", []) if r["outcome"] == "warn"],
    }


async def intake(
    sessions: async_sessionmaker[AsyncSession],
    deps: ReimbursementDeps,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    message: str,
    mode: Mode,
    run_id: uuid.UUID | None = None,
    receipt_text: str | None = None,
) -> IntakeResult:
    async with sessions() as session:
        org = await session.get(Organization, org_id)
        user = await session.get(User, user_id)
        policy = load_expense_policy(org.slug) if org is not None else None
        department_id = user.department_id if user is not None else None
    if policy is None or user is None:
        return IntakeResult(
            "no_policy", "Your organization has no expense policy on file, so I can't file this."
        )

    today = deps.today()
    extractor = deps.extractor_for(policy.category_names())
    report = await asyncio.to_thread(extractor.from_text, message, today=today)
    if receipt_text:
        from_receipt = await asyncio.to_thread(extractor.receipt_from_text, receipt_text)
        report = merge_receipt(report, from_receipt)
    if not report.complete:
        return IntakeResult("incomplete", _incomplete_reply(report, policy))

    claim = _claim(report)
    async with sessions() as session:
        repo = ReimbursementRepository(session, org_id)
        prior = [
            PriorClaim(str(r.id), r.category, r.amount, r.expense_date)
            for r in await repo.same_day_claims(user_id, claim.expense_date)
        ]
        rules = evaluate(claim, policy, today=today, prior_claims=prior)
        summary = (
            f"{claim.category}, {_money(claim.amount, claim.currency)}, "
            f"{claim.expense_date.isoformat()}"
        )
        level = LEVEL_LABELS[rules.approval_level]
        if mode == "check":
            reply = _rules_reply(
                rules,
                passed_text=f"This claim ({summary}) meets policy {rules.policy}. If you submit "
                f"it, it will need approval from {level}.",
            )
            return IntakeResult("checked" if rules.passed else "rules_failed", reply)

        fields = report.request.model_dump(
            include={"category", "amount", "currency", "expense_date", "description"}
        )
        receipt = report.request.receipt
        request = await open_draft(
            repo,
            user_id=user_id,
            department_id=department_id,
            run_id=run_id,
            fields=fields,
            receipt=receipt.model_dump(mode="json") if receipt is not None else None,
        )
        validation = {"validation": rules.to_json()}
        if not rules.passed:
            await transition(
                repo,
                request,
                S.REJECTED,
                actor_user_id=None,
                reason="rules_failed",
                values=validation,
            )
            await session.commit()
            return IntakeResult(
                "rules_failed", _rules_reply(rules, passed_text=""), request_id=request.id
            )
        await transition(
            repo, request, S.VALIDATED, actor_user_id=None, reason="rules_passed", values=validation
        )
        await transition(
            repo, request, S.PENDING_APPROVAL, actor_user_id=user_id, reason="approval_requested"
        )
        await session.commit()
        reply = _rules_reply(
            rules,
            passed_text=f"Your claim ({summary}) passed the policy checks and is waiting for "
            f"approval from {level}.",
        )
        return IntakeResult(
            "awaiting_approval", reply, request_id=request.id, approval=approval_view(request)
        )
