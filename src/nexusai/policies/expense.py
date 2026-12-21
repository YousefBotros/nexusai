"""Expense category limits, taken from each organization's current expense policy table.

The limits are checked in as data (one file per organization slug) instead of being parsed from
the corpus at request time: rules must be deterministic and never depend on retrieval or a model.
`tests/unit/policies/test_expense_policy.py` fails if a file drifts from its source document.
"""

import json
from datetime import date
from decimal import Decimal
from functools import cache
from importlib import resources
from typing import Literal

from pydantic import BaseModel, ConfigDict

LimitUnit = Literal["day", "person", "night", "mile", "month"]


class ExpenseCategoryLimit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    category: str
    # None means the policy sets no amount ("Reasonable cost").
    limit: Decimal | None
    # None with a limit means a flat amount (e.g. "$0"); None without one means no amount at all.
    unit: LimitUnit | None
    notes: str

    def rendered_limit(self) -> str:
        """The limit as the policy table writes it, e.g. "$75 per day"."""
        if self.limit is None:
            return "Reasonable cost"
        amount = f"${self.limit.normalize():f}"
        return amount if self.unit is None else f"{amount} per {self.unit}"


ApprovalLevel = Literal["manager", "head_of_department", "executive"]


class _Sourced(BaseModel):
    """A rule value with the policy sentence it comes from, checked against the document."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str


class ReceiptThreshold(_Sourced):
    # A receipt is required when the amount is strictly greater than this.
    amount: Decimal


class SubmissionWindow(_Sourced):
    days: int


class PerDiem(_Sourced):
    category: str
    amount: Decimal
    unit: LimitUnit
    # Categories a per diem replaces: claiming both for the same day is a duplicate.
    replaces: tuple[str, ...]


class ApprovalTier(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    up_to: Decimal | None  # inclusive; None is the open top tier
    level: ApprovalLevel


class ApprovalTiers(_Sourced):
    tiers: tuple[ApprovalTier, ...]

    def level_for(self, amount: Decimal) -> ApprovalLevel:
        for tier in self.tiers:
            if tier.up_to is None or amount <= tier.up_to:
                return tier.level
        return self.tiers[-1].level


class ExpenseRules(BaseModel):
    """The policy's general rules (section 2 and the approval section), as data."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt_required_over: ReceiptThreshold
    receipt_exempt_categories: tuple[str, ...]
    submission_window: SubmissionWindow
    per_diem: PerDiem | None
    approval_tiers: ApprovalTiers


class ExpensePolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    document_code: str
    version: str
    effective_date: date
    source_path: str
    currency: str
    categories: tuple[ExpenseCategoryLimit, ...]
    rules: ExpenseRules

    def category_names(self) -> list[str]:
        """Every category a claim may use, including the per diem if the policy has one."""
        names = [c.category for c in self.categories]
        if self.rules.per_diem is not None:
            names.append(self.rules.per_diem.category)
        return names

    def limit_for(self, category: str) -> ExpenseCategoryLimit | None:
        return next((c for c in self.categories if c.category == category), None)


@cache
def load_expense_policy(org_slug: str) -> ExpensePolicy | None:
    """The current expense policy for an organization, or None if it has none on file.

    `org_slug` must come from the caller's organization row, never from user or model text.
    """
    if not org_slug.isalnum():
        return None
    resource = resources.files("nexusai.policies").joinpath("data", f"{org_slug}.json")
    if not resource.is_file():
        return None
    return ExpensePolicy.model_validate(json.loads(resource.read_text(encoding="utf-8")))
