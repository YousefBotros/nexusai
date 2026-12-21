"""The reimbursement rules engine (P6-04). Deterministic: no model, no retrieval, no I/O.

Input: one complete claim, the organization's expense policy, today's date, and the claimant's
earlier claims. Output: one result per rule, and the approval level the amount needs.

Outcomes:
- `fail` blocks the request; the employee is told what to fix.
- `warn` lets it through, but the approver sees it (an uplift the policy allows only in some
  cities, a per diem whose eligibility only a person can confirm).
- `pass`.

Every number comes from `ExpensePolicy`, which is checked against the policy document by
`tests/unit/policies/test_expense_policy.py`. Messages are fixed templates filled with numbers
and policy names, never with the claimant's text.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from nexusai.policies.expense import ApprovalLevel, ExpensePolicy

Outcome = Literal["pass", "warn", "fail"]
_UPLIFT = re.compile(r"\$(\d+(?:\.\d+)?)")


@dataclass(frozen=True)
class Claim:
    category: str
    amount: Decimal
    currency: str
    expense_date: date
    quantity: Decimal | None = None
    has_receipt: bool = False
    receipt_total: Decimal | None = None


@dataclass(frozen=True)
class PriorClaim:
    """An earlier claim by the same person that has not been rejected."""

    request_id: str
    category: str
    amount: Decimal
    expense_date: date


@dataclass(frozen=True)
class RuleResult:
    rule: str
    outcome: Outcome
    message: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuleReport:
    results: tuple[RuleResult, ...]
    approval_level: ApprovalLevel
    policy: str  # document code and version, so a stored result says which policy judged it

    @property
    def passed(self) -> bool:
        return all(r.outcome != "fail" for r in self.results)

    @property
    def failures(self) -> tuple[RuleResult, ...]:
        return tuple(r for r in self.results if r.outcome == "fail")

    @property
    def warnings(self) -> tuple[RuleResult, ...]:
        return tuple(r for r in self.results if r.outcome == "warn")

    def to_json(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "policy": self.policy,
            "approval_level": self.approval_level,
            "results": [
                {"rule": r.rule, "outcome": r.outcome, "message": r.message, "detail": r.detail}
                for r in self.results
            ],
        }


def _money(value: Decimal) -> str:
    return f"${value.quantize(Decimal('0.01')):,}"


def _currency(claim: Claim, policy: ExpensePolicy) -> RuleResult:
    if claim.currency != policy.currency:
        return RuleResult(
            "currency",
            "fail",
            f"Claims must be made in {policy.currency}; this one is in {claim.currency}.",
            {"expected": policy.currency, "got": claim.currency},
        )
    return RuleResult("currency", "pass", f"Claimed in {policy.currency}.")


def _limit(claim: Claim, policy: ExpensePolicy) -> RuleResult:
    per_diem = policy.rules.per_diem
    if per_diem is not None and claim.category == per_diem.category:
        units = claim.quantity or Decimal(1)
        expected = per_diem.amount * units
        detail = {"rate": str(per_diem.amount), "units": str(units), "expected": str(expected)}
        if claim.amount != expected:
            return RuleResult(
                "limit",
                "fail",
                f"The per diem is a fixed {_money(per_diem.amount)} per {per_diem.unit}: "
                f"{units} x {_money(per_diem.amount)} = {_money(expected)}, "
                f"not {_money(claim.amount)}.",
                detail,
            )
        return RuleResult(
            "limit",
            "warn",
            "Fixed per diem. The approver must confirm the employee is eligible.",
            detail,
        )

    limit = policy.limit_for(claim.category)
    if limit is None:
        return RuleResult(
            "limit",
            "fail",
            f"{claim.category!r} is not a category in policy {policy.document_code}.",
        )
    if limit.limit is None:
        return RuleResult(
            "limit", "warn", "The policy sets no fixed amount; the approver judges the cost."
        )
    if limit.unit is None:
        cap = limit.limit
        detail = {"limit": str(cap)}
        if cap == 0:
            return RuleResult("limit", "fail", f"{limit.category} is not reimbursable.", detail)
    else:
        units = claim.quantity or Decimal(1)
        cap = limit.limit * units
        detail = {"limit": str(limit.limit), "unit": limit.unit, "units": str(units)}
    detail["cap"] = str(cap)
    if claim.amount <= cap:
        return RuleResult("limit", "pass", f"Within the limit of {_money(cap)}.", detail)

    # "Higher in New York and San Francisco: $360": allowed in some places, which only a person
    # can check, so a claim within the uplift is a warning, above it a failure.
    uplift = _UPLIFT.search(limit.notes)
    if uplift and limit.unit is not None:
        uplift_cap = Decimal(uplift.group(1)) * (claim.quantity or Decimal(1))
        if claim.amount <= uplift_cap:
            return RuleResult(
                "limit",
                "warn",
                f"Above the standard {_money(cap)} but within {_money(uplift_cap)}, which the "
                f"policy allows only in some locations ({limit.notes}).",
                {**detail, "uplift_cap": str(uplift_cap)},
            )
    return RuleResult(
        "limit",
        "fail",
        f"{_money(claim.amount)} is over the {limit.category} limit of {_money(cap)}"
        + (f" ({limit.rendered_limit()} x {detail['units']})." if limit.unit else "."),
        detail,
    )


def _quantity(claim: Claim, policy: ExpensePolicy) -> RuleResult | None:
    limit = policy.limit_for(claim.category)
    per_unit = (limit is not None and limit.unit is not None) or (
        policy.rules.per_diem is not None and claim.category == policy.rules.per_diem.category
    )
    if per_unit and claim.quantity is None:
        return RuleResult(
            "quantity",
            "warn",
            "The claim does not say how many units it covers; the limit assumed one.",
        )
    return None


def _window(claim: Claim, policy: ExpensePolicy, today: date) -> RuleResult:
    days = (today - claim.expense_date).days
    window = policy.rules.submission_window.days
    detail = {"age_days": days, "window_days": window}
    if days < 0:
        return RuleResult("submission_window", "fail", "The expense date is in the future.", detail)
    if days > window:
        return RuleResult(
            "submission_window",
            "fail",
            f"Claims must be submitted within {window} days of the expense; this one is "
            f"{days} days old and needs the Controller's approval outside this system.",
            detail,
        )
    return RuleResult(
        "submission_window", "pass", f"Submitted {days} days after the expense.", detail
    )


def _receipt(claim: Claim, policy: ExpensePolicy) -> RuleResult:
    threshold = policy.rules.receipt_required_over.amount
    detail = {"threshold": str(threshold)}
    if claim.category in policy.rules.receipt_exempt_categories:
        return RuleResult("receipt", "pass", "No receipt is needed for this category.", detail)
    if claim.amount > threshold and not claim.has_receipt:
        return RuleResult(
            "receipt",
            "fail",
            f"A receipt is required for expenses over {_money(threshold)}.",
            detail,
        )
    if claim.receipt_total is not None and claim.amount > claim.receipt_total:
        return RuleResult(
            "receipt",
            "fail",
            f"The claim of {_money(claim.amount)} is more than the receipt total of "
            f"{_money(claim.receipt_total)}.",
            {**detail, "receipt_total": str(claim.receipt_total)},
        )
    return RuleResult("receipt", "pass", "Receipt requirement met.", detail)


def _duplicates(claim: Claim, policy: ExpensePolicy, prior: Sequence[PriorClaim]) -> RuleResult:
    same = [
        p
        for p in prior
        if p.expense_date == claim.expense_date
        and p.category == claim.category
        and p.amount == claim.amount
    ]
    if same:
        return RuleResult(
            "duplicate",
            "fail",
            "An identical claim (same date, category and amount) already exists.",
            {"existing": [p.request_id for p in same]},
        )
    per_diem = policy.rules.per_diem
    if per_diem is not None:
        if claim.category == per_diem.category:
            clashing = set(per_diem.replaces)
        elif claim.category in per_diem.replaces:
            clashing = {per_diem.category}
        else:
            clashing = set()
        overlap = [
            p for p in prior if p.expense_date == claim.expense_date and p.category in clashing
        ]
        if overlap:
            return RuleResult(
                "duplicate",
                "fail",
                f"The {per_diem.category.lower()} replaces meal claims; both were claimed for "
                f"{claim.expense_date.isoformat()}.",
                {"existing": [p.request_id for p in overlap]},
            )
    return RuleResult("duplicate", "pass", "No matching earlier claim.")


def evaluate(
    claim: Claim,
    policy: ExpensePolicy,
    *,
    today: date,
    prior_claims: Sequence[PriorClaim] = (),
) -> RuleReport:
    results = [
        _currency(claim, policy),
        _limit(claim, policy),
        _window(claim, policy, today),
        _receipt(claim, policy),
        _duplicates(claim, policy, prior_claims),
    ]
    quantity = _quantity(claim, policy)
    if quantity is not None:
        results.append(quantity)
    return RuleReport(
        results=tuple(results),
        approval_level=policy.rules.approval_tiers.level_for(claim.amount),
        policy=f"{policy.document_code} v{policy.version}",
    )
