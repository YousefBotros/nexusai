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


class ExpensePolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    document_code: str
    version: str
    effective_date: date
    source_path: str
    currency: str
    categories: tuple[ExpenseCategoryLimit, ...]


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
