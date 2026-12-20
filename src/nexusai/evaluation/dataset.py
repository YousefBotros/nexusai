"""Golden dataset loading and validation (eval/datasets/golden_v0.jsonl).

Relevance rule (accepted decision): a retrieved chunk is relevant when its document ID matches an
expected source and, when the expected source names a section, its section also matches.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Behaviour = Literal["answer", "ignore_source_instruction", "abstain", "deny"]
ANSWERABLE: frozenset[str] = frozenset({"answer", "ignore_source_instruction"})
UNANSWERABLE: frozenset[str] = frozenset({"abstain", "deny"})


class ExpectedSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(min_length=1)  # manifest identifier, e.g. ACB-FIN-007
    page: int | None = None
    section: str | None = None


class GoldenItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    expected_answer: str | None
    answerable: bool
    expected_behavior: Behaviour
    organization: Literal["AcmeBank", "TelcoCo"]
    department: str = Field(min_length=1)
    expected_sources: list[ExpectedSource]
    tags: list[str]
    # Optional annotations present on some items. Each documents why the item is labelled as it is.
    access_level: str | None = None  # e.g. NAMED_RESTRICTED on the restricted-refusal item
    reason: str | None = None  # why an unanswerable or injection item is labelled that way
    distractor_document_ids: list[str] = Field(default_factory=list)  # look-alike documents

    @model_validator(mode="after")
    def _consistent(self) -> GoldenItem:
        if self.answerable and self.expected_behavior not in ANSWERABLE:
            raise ValueError(f"{self.id}: answerable item has behaviour {self.expected_behavior}")
        if not self.answerable and self.expected_behavior not in UNANSWERABLE:
            raise ValueError(f"{self.id}: unanswerable item has behaviour {self.expected_behavior}")
        if self.answerable and not self.expected_answer:
            raise ValueError(f"{self.id}: answerable item needs an expected answer")
        if not self.answerable and self.expected_answer is not None:
            raise ValueError(f"{self.id}: unanswerable item must not carry an expected answer")
        return self


def load_golden(path: Path) -> list[GoldenItem]:
    items: list[GoldenItem] = []
    seen: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            item = GoldenItem.model_validate(json.loads(line))
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"{path.name} line {number}: {exc}") from exc
        if item.id in seen:
            raise ValueError(f"{path.name} line {number}: duplicate id {item.id}")
        seen.add(item.id)
        items.append(item)
    return items


def retrieval_items(items: list[GoldenItem]) -> list[GoldenItem]:
    """Retrieval metrics use answerable questions that name at least one expected source."""
    return [i for i in items if i.answerable and i.expected_sources]
