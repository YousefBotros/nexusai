"""Workflow planning (ADR-0010 decision 4).

The model proposes a plan; code decides whether it may run. A plan is rejected as a whole, before
any step executes, if it names an unknown tool, has arguments its tool's input model rejects,
refers to an unknown step, depends on itself or forms a cycle. Accepted plans come back in a
dependency-respecting order, so the executor never has to reason about the graph again.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nexusai.agents.tools.errors import UnknownToolError
from nexusai.agents.tools.registry import ToolRegistry
from nexusai.llm.base import LLMClient, LLMError
from nexusai.llm.prompts import PromptTemplate, load_prompt

MAX_PLAN_STEPS = 6
MAX_MESSAGE_CHARS = 2000
PLANNER_ATTEMPTS = 2


class _Step(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9_]{1,16}$")
    tool: str = Field(min_length=1, max_length=64)
    args: dict[str, Any]
    depends_on: list[str] = Field(default_factory=list, max_length=MAX_PLAN_STEPS)


class _Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    steps: list[_Step] = Field(min_length=1, max_length=MAX_PLAN_STEPS)


@dataclass(frozen=True)
class PlannedStep:
    id: str
    tool: str
    args: dict[str, Any]
    risk: str
    depends_on: tuple[str, ...]

    def to_state(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tool": self.tool,
            "args": self.args,
            "risk": self.risk,
            "depends_on": list(self.depends_on),
        }


@dataclass(frozen=True)
class PlanResult:
    steps: tuple[PlannedStep, ...]
    rejection: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    @property
    def accepted(self) -> bool:
        return self.rejection is None


def _rejected(reason: str) -> PlanResult:
    return PlanResult(steps=(), rejection=reason)


def validate_plan(raw: object, registry: ToolRegistry) -> PlanResult:
    try:
        plan = _Plan.model_validate(raw)
    except ValidationError:
        return _rejected("malformed_plan")
    ids = [s.id for s in plan.steps]
    if len(set(ids)) != len(ids):
        return _rejected("duplicate_step_id")
    steps: dict[str, PlannedStep] = {}
    for s in plan.steps:
        try:
            spec = registry.get(s.tool)
        except UnknownToolError:
            return _rejected("unknown_tool")
        try:
            # Normalised through the input model, so the executor runs exactly what was checked.
            args = spec.input_model.model_validate(s.args).model_dump(mode="json")
        except ValidationError:
            return _rejected("invalid_arguments")
        if s.id in s.depends_on or any(d not in ids for d in s.depends_on):
            return _rejected("invalid_dependency")
        steps[s.id] = PlannedStep(s.id, s.tool, args, spec.risk.value, tuple(s.depends_on))
    ordered = _topological(ids, steps)
    if ordered is None:
        return _rejected("dependency_cycle")
    return PlanResult(steps=tuple(ordered))


def _topological(ids: Sequence[str], steps: dict[str, PlannedStep]) -> list[PlannedStep] | None:
    """Kahn's algorithm, picking ready steps in the model's order so output is deterministic."""
    done: set[str] = set()
    ordered: list[PlannedStep] = []
    while len(ordered) < len(ids):
        ready = [i for i in ids if i not in done and set(steps[i].depends_on) <= done]
        if not ready:
            return None
        done.add(ready[0])
        ordered.append(steps[ready[0]])
    return ordered


class WorkflowPlanner:
    def __init__(
        self,
        llm: LLMClient,
        *,
        prompt: PromptTemplate | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self._llm = llm
        self._prompt = prompt or load_prompt("workflow_plan", "v1")
        self._timeout = timeout_s

    def plan(self, message: str, registry: ToolRegistry) -> PlanResult:
        catalogue = json.dumps([spec.describe() for spec in registry.specs()], sort_keys=True)
        user = self._prompt.render_user(tools=catalogue, message=message[:MAX_MESSAGE_CHARS])
        for attempt in range(PLANNER_ATTEMPTS):
            try:
                response = self._llm.complete(
                    system=self._prompt.system, user=user, json_mode=True, timeout_s=self._timeout
                )
            except LLMError as exc:
                if exc.retryable and attempt + 1 < PLANNER_ATTEMPTS:
                    continue
                return _rejected("model_unavailable")
            try:
                raw = json.loads(response.text)
            except ValueError:
                return _rejected("malformed_plan")
            return replace(
                validate_plan(raw, registry),
                prompt_tokens=response.prompt_tokens,
                completion_tokens=response.completion_tokens,
            )
        return _rejected("model_unavailable")  # pragma: no cover - loop always returns
