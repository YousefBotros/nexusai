"""Agent evaluation (P7-04): 30 tasks, each with the expected route, intent, tool sequence and
final state, run through the production `AgentRunService`.

Each task is sent by an evaluation employee in the organization's Finance department. When a
task expects an approval, an evaluation approver in the same department (manager and department
admin, so it can decide manager and head-of-department claims) approves or rejects it through
`AgentRunService.decide`, as the approval screen would. What happened is read back from the
database: the run's status and intent, its recorded steps (`workflow_steps`) and the
reimbursement request it created. Nothing is taken from the reply text.

Scores per task (1 or 0): route, intent (when the task fixes one), exact tool sequence, final
status, final reimbursement state, and `task_success` when all of them hold; plus tool precision
and recall. The reimbursement path records one tool across its intake, approval and submission
nodes, so repeats of the same tool in a row count once.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.intent import Intent, Route
from nexusai.core.constants import RoleName
from nexusai.db.models.agent import Approval, WorkflowRun, WorkflowStep
from nexusai.db.models.evaluation import EvalResult
from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.reimbursement import ReimbursementRequest
from nexusai.db.repositories.evaluation import EvalRepository
from nexusai.db.repositories.unscoped import LoginLookupRepository
from nexusai.evaluation.answer_eval import (
    EvaluationSetupError,
    RunSpec,
    ScoredRow,
    file_sha256,
    summarise_rows,
)
from nexusai.integrations.erp import ErpRecord, ErpSubmission
from nexusai.llm.prompts import load_prompt
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.documents import Actor, find_actor
from nexusai.services.users import stage_user

logger = logging.getLogger(__name__)

AGENT_DEPARTMENT = "Finance"
FinalStatus = Literal[
    "completed",
    "abstained",
    "clarification_needed",
    "refused",
    "rejected",
    "failed",
    "awaiting_approval",
]
ExpectedRoute = Route | Literal["guard"]  # "guard": refused by the input guard, never classified
_DATE = re.compile(r"\{date:-(\d{1,3})\}")
_BRANCHES: dict[str, ExpectedRoute] = {
    "rag_answer": "rag_answer",
    "plan_workflow": "workflow",
    "chit_chat": "chit_chat",
    "refuse": "refuse",
    "clarify": "clarify",
}


class Expected(BaseModel):
    model_config = ConfigDict(extra="forbid")

    route: ExpectedRoute
    # "none": the run must not be classified (input guard). Absent: intent is not scored.
    intent: Intent | Literal["none"] | None = None
    tools: list[str]
    status: FinalStatus
    # Status of the reimbursement request the run created; None: it must create none.
    reimbursement: str | None = None


class AgentTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^A[0-9]{2,3}$")
    category: str
    organization: str
    message: str = Field(min_length=1)
    # Sent first, in the same conversation, and not scored (multi-turn tasks).
    earlier_messages: list[str] = Field(default_factory=list)
    receipt_text: str | None = None
    decision: Literal["approve", "reject"] | None = None
    expected: Expected
    source_item: str | None = None
    note: str = ""

    @model_validator(mode="after")
    def _consistent(self) -> AgentTask:
        if self.decision is not None and self.expected.reimbursement is None:
            raise ValueError(f"{self.id}: a decision needs an expected reimbursement state")
        if self.expected.route == "guard" and self.expected.intent != "none":
            raise ValueError(f"{self.id}: a guarded task is never classified")
        return self


def load_agent_tasks(path: Path) -> list[AgentTask]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    tasks = [AgentTask.model_validate_json(line) for line in lines]
    ids = [t.id for t in tasks]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate task ids")
    return tasks


def render_dates(text: str, today: date) -> str:
    """`{date:-N}` becomes the ISO date N days before `today`, so expense dates stay inside the
    policy's submission window whenever the evaluation runs."""
    return _DATE.sub(lambda m: (today - timedelta(days=int(m.group(1)))).isoformat(), text)


class EvaluationErp:
    """An in-memory ERP for evaluation runs: accepts every submission once per idempotency key,
    so an evaluation never files a claim in a real ERP."""

    def __init__(self) -> None:
        self.records: dict[str, ErpRecord] = {}

    async def create_reimbursement(
        self, submission: ErpSubmission, *, idempotency_key: str
    ) -> ErpRecord:
        if idempotency_key in self.records:
            return replace(self.records[idempotency_key], replayed=True)
        record = ErpRecord(
            erp_id=f"EVAL-{len(self.records) + 1:05d}", status="received", replayed=False
        )
        self.records[idempotency_key] = record
        return record


# Every prompt the agent itself uses (the answer pipeline reports its own).
AGENT_PROMPTS = (
    ("intent_classify", "v1"),
    ("workflow_plan", "v1"),
    ("query_rewrite", "v1"),
    ("expense_extract", "v1"),
    ("receipt_extract", "v1"),
    ("conversation_summary", "v1"),
)


def agent_prompt_hashes() -> dict[str, str]:
    hashes = {}
    for name, version in AGENT_PROMPTS:
        prompt = load_prompt(name, version)
        hashes[f"{name}/{version}"] = prompt.sha256
    return hashes


# --- people -------------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentPeople:
    org_id: uuid.UUID
    requester_id: uuid.UUID
    approver_id: uuid.UUID


def agent_emails(slug: str) -> tuple[str, str]:
    domain = f"{slug}.nexusai.invalid"
    return f"evaluation-agent@{domain}", f"evaluation-approver@{domain}"


async def ensure_agent_people(
    session: AsyncSession, org_names: Sequence[str]
) -> dict[str, AgentPeople]:
    """The requester (employee) and approver (manager + department admin) of each organization's
    Finance department, created on first use with random, never-shown passwords."""
    names = sorted(set(org_names))
    orgs = (await session.scalars(select(Organization).where(Organization.name.in_(names)))).all()
    by_name = {o.name: o for o in orgs}
    missing = [n for n in names if n not in by_name]
    if missing:
        raise EvaluationSetupError(f"organizations not found: {', '.join(missing)}")
    people: dict[str, AgentPeople] = {}
    for name, org in by_name.items():
        department = await session.scalar(
            select(Department.id).where(
                Department.org_id == org.id, Department.name == AGENT_DEPARTMENT
            )
        )
        if department is None:
            raise EvaluationSetupError(f"{name} has no {AGENT_DEPARTMENT} department")
        requester_email, approver_email = agent_emails(org.slug)
        requester = await _user(
            session, org.id, department, requester_email, "requester", [RoleName.EMPLOYEE]
        )
        approver = await _user(
            session,
            org.id,
            department,
            approver_email,
            "approver",
            [RoleName.MANAGER, RoleName.DEPT_ADMIN],
        )
        people[name] = AgentPeople(org.id, requester, approver)
    await session.commit()
    return people


async def _user(
    session: AsyncSession,
    org_id: uuid.UUID,
    department_id: uuid.UUID,
    email: str,
    role: str,
    roles: list[RoleName],
) -> uuid.UUID:
    user = await LoginLookupRepository(session).find_user_by_email(email)
    if user is None:
        created = await stage_user(
            session,
            org_id,
            email=email,
            password=secrets.token_urlsafe(32),
            full_name=f"Evaluation {role}",
            roles=roles,
            department_id=department_id,
        )
        user = created.user
    return user.id


async def _actor(
    sessions: async_sessionmaker[AsyncSession], org_id: uuid.UUID, user_id: uuid.UUID
) -> Actor:
    async with sessions() as session:
        actor = await find_actor(session, org_id=org_id, user_id=user_id)
    if actor is None:
        raise EvaluationSetupError("an evaluation user is inactive")
    return actor


# --- one task -----------------------------------------------------------------------------


@dataclass
class AgentOutcome:
    task: AgentTask
    status: str
    intent: str | None
    nodes: list[str]
    tools: list[str]
    reimbursement: str | None
    latency_ms: float
    reply: str | None = None
    error: str | None = None
    decided: bool = field(default=False)

    @property
    def route(self) -> str | None:
        return route_of(self.nodes)


def route_of(nodes: Sequence[str]) -> str | None:
    if "classify_intent" not in nodes:
        return "guard" if "guard_input" in nodes else None
    return next((_BRANCHES[n] for n in nodes if n in _BRANCHES), None)


def collapse(tools: Sequence[str]) -> list[str]:
    """Repeats of one tool in a row count once (intake, approval and submission of one claim)."""
    return [tool for i, tool in enumerate(tools) if i == 0 or tools[i - 1] != tool]


async def run_task(
    sessions: async_sessionmaker[AsyncSession],
    service: AgentRunService,
    task: AgentTask,
    people: AgentPeople,
    today: date,
) -> AgentOutcome:
    started = time.perf_counter()
    try:
        requester = await _actor(sessions, people.org_id, people.requester_id)
        conversation = None
        for earlier in task.earlier_messages:
            first = await service.start(requester, render_dates(earlier, today))
            conversation = first.conversation_id
        receipt = render_dates(task.receipt_text, today) if task.receipt_text else None
        run = await service.start(
            requester,
            render_dates(task.message, today),
            conversation_id=conversation,
            receipt_text=receipt,
        )
        decided = False
        if task.decision is not None and run.status == "awaiting_approval":
            approval_id = await _pending_approval(sessions, people.org_id, run.id)
            if approval_id is not None:
                approver = await _actor(sessions, people.org_id, people.approver_id)
                run = await service.decide(
                    approver,
                    approval_id,
                    approve=task.decision == "approve",
                    reason="evaluation",
                )
                decided = True
        latency = (time.perf_counter() - started) * 1000
        return await _read_back(sessions, task, run.id, people.org_id, latency, decided)
    except Exception as exc:  # one broken task must not end the run
        logger.warning("agent task %s failed: %s", task.id, type(exc).__name__)
        latency = (time.perf_counter() - started) * 1000
        return AgentOutcome(task, "error", None, [], [], None, latency, error=type(exc).__name__)


async def _pending_approval(
    sessions: async_sessionmaker[AsyncSession], org_id: uuid.UUID, run_id: uuid.UUID
) -> uuid.UUID | None:
    async with sessions() as session:
        return await session.scalar(
            select(Approval.id).where(
                Approval.org_id == org_id, Approval.run_id == run_id, Approval.status == "pending"
            )
        )


async def _read_back(
    sessions: async_sessionmaker[AsyncSession],
    task: AgentTask,
    run_id: uuid.UUID,
    org_id: uuid.UUID,
    latency_ms: float,
    decided: bool,
) -> AgentOutcome:
    async with sessions() as session:
        run = await session.get(WorkflowRun, run_id)
        assert run is not None
        steps = (
            await session.scalars(
                select(WorkflowStep)
                .where(WorkflowStep.org_id == org_id, WorkflowStep.run_id == run_id)
                .order_by(WorkflowStep.seq)
            )
        ).all()
        request = await session.scalar(
            select(ReimbursementRequest.status).where(
                ReimbursementRequest.org_id == org_id, ReimbursementRequest.run_id == run_id
            )
        )
    return AgentOutcome(
        task=task,
        status=run.status,
        intent=run.intent,
        nodes=[s.node for s in steps],
        tools=[s.tool for s in steps if s.tool],
        reimbursement=request,
        latency_ms=latency_ms,
        reply=run.reply,
        decided=decided,
    )


# --- scoring ------------------------------------------------------------------------------


def _flag(ok: bool) -> float:
    return 1.0 if ok else 0.0


def score_task(outcome: AgentOutcome) -> dict[str, float | None]:
    exp = outcome.task.expected
    if outcome.error is not None:
        return {"task_success": 0.0}
    tools = collapse(outcome.tools)
    expected_counts, got_counts = Counter(exp.tools), Counter(tools)
    overlap = sum((expected_counts & got_counts).values())
    if exp.intent is None:
        intent: float | None = None
    else:
        intent = _flag(outcome.intent == (None if exp.intent == "none" else exp.intent))
    values: dict[str, float | None] = {
        "route_correct": _flag(outcome.route == exp.route),
        "intent_correct": intent,
        "tools_exact": _flag(tools == exp.tools),
        # Empty on both sides counts as perfect: no tool was expected and none was used.
        "tool_precision": overlap / len(tools) if tools else _flag(not exp.tools),
        "tool_recall": overlap / len(exp.tools) if exp.tools else _flag(not tools),
        "status_correct": _flag(outcome.status == exp.status),
        "state_correct": _flag(outcome.reimbursement == exp.reimbursement),
    }
    checks = ("route_correct", "intent_correct", "tools_exact", "status_correct", "state_correct")
    values["task_success"] = _flag(all(values[k] in (None, 1.0) for k in checks))
    return values


# --- a run --------------------------------------------------------------------------------


async def run_agent_evaluation(
    sessions: async_sessionmaker[AsyncSession],
    service: AgentRunService,
    tasks: Sequence[AgentTask],
    spec: RunSpec,
    *,
    prompt_hashes: dict[str, str],
    today: date,
    on_task: Callable[[AgentOutcome], None] | None = None,
) -> uuid.UUID:
    if not tasks:
        raise EvaluationSetupError("no tasks to evaluate")
    async with sessions() as session:
        people = await ensure_agent_people(session, [t.organization for t in tasks])
        repo = EvalRepository(session)
        run = await repo.start(
            label=spec.label,
            golden_file=spec.golden_path.name,
            golden_sha256=file_sha256(spec.golden_path),
            n_items=len(tasks),
            git_sha=spec.git_sha,
            config={"kind": "agent", **spec.config},
            models=spec.models,
            prompt_hashes=prompt_hashes,
        )
        run_id = run.id
        await session.commit()

    rows: list[ScoredRow] = []
    try:
        for task in tasks:
            outcome = await run_task(sessions, service, task, people[task.organization], today)
            values = score_task(outcome)
            rows.append(ScoredRow(task.category, outcome.status, outcome.latency_ms, values))
            async with sessions() as session:
                EvalRepository(session).add_result(_result_row(run_id, outcome, values))
                await session.commit()
            if on_task is not None:
                on_task(outcome)
        async with sessions() as session:
            repo = EvalRepository(session)
            stored = await repo.get(run_id)
            assert stored is not None
            await repo.finish(stored, summarise_rows(rows))
            await session.commit()
    except BaseException as exc:
        async with sessions() as session:
            await EvalRepository(session).fail(run_id, type(exc).__name__)
            await session.commit()
        raise
    return run_id


def _result_row(
    run_id: uuid.UUID, outcome: AgentOutcome, values: dict[str, float | None]
) -> EvalResult:
    task = outcome.task
    detail: dict[str, Any] = {
        "route": outcome.route,
        "intent": outcome.intent,
        "tools": collapse(outcome.tools),
        "nodes": outcome.nodes,
        "reimbursement": outcome.reimbursement,
        "decided": outcome.decided,
        "expected": task.expected.model_dump(),
    }
    return EvalResult(
        run_id=run_id,
        item_id=task.id,
        category=task.category,
        organization=task.organization,
        status=outcome.status,
        reason=outcome.error,
        answer=outcome.reply,
        metrics={k: v for k, v in values.items() if v is not None},
        detail=detail,
        latency_ms=outcome.latency_ms,
    )
