"""The workflow subgraph (ADR-0010 decisions 1, 4 and 6; ADR-0011 decision 4).

plan_workflow -> (approval_gate? -> run_step)* -> finish
plan_workflow -> reimbursement_intake -> reimbursement_gate -> reimbursement_submit   (P6-05)

A plan that uses an expense tool takes the reimbursement path instead of running its steps. The
planner only chooses the path: its arguments are discarded, the fields are extracted from the
employee's own words and checked by the rules engine, and the approver sees the stored request.

The validated plan lives in state and `run_step` executes exactly one step per pass, routing back
through `_next` each time. That keeps execution resumable from a checkpoint after any step. A
`sensitive` step first passes `approval_gate`, which pauses the run with `interrupt`; because the
gate is its own node, resuming re-runs only the gate, never a step that already finished.

The final reply is composed here from the tools' typed outputs, never from model text.
"""

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt

from nexusai.agents.graph import (
    ABSTAIN_REPLY,
    LOST_ACCESS_REPLY,
    STEP_LIMIT_REPLY,
    AgentDeps,
    LostAccess,
    Node,
    add_node,
    query_of,
    tool_context,
)
from nexusai.agents.state import AgentState
from nexusai.agents.tools.errors import ToolError
from nexusai.db.models.reimbursement import ReimbursementStatus
from nexusai.db.repositories.reimbursement import ReimbursementRepository
from nexusai.workflows.intake import intake
from nexusai.workflows.reimbursement import transition
from nexusai.workflows.submission import submit

REJECTED_REPLY = "Your request was not approved, so that step was not carried out."
PLAN_REJECTED_REPLY = (
    "I couldn't work out a safe way to do that, so nothing was done. Could you rephrase the "
    "request?"
)


REIMBURSEMENT_REJECTED_REPLY = (
    "Your reimbursement request was not approved, so nothing was submitted."
)
REIMBURSEMENT_EXPIRED_REPLY = (
    "Your reimbursement request expired before anyone approved it, so nothing was submitted. "
    "Please send it again."
)
# Tools that send a plan down the reimbursement path; "check" never stores or submits anything.
_EXPENSE_TOOLS = {"create_reimbursement_request": "submit", "validate_expense": "check"}
# How many earlier user turns join the latest message for extraction, so details given in
# answer to a follow-up question count. Only the user's own words: grounding stays valid.
_INTAKE_USER_TURNS = 3


def _failed(reply: str) -> dict[str, Any]:
    return {"reply": reply, "status": "failed", "citations": []}


# -- reply composition -------------------------------------------------------------------------


def _policy_summary(out: dict[str, Any]) -> str:
    if not out["available"]:
        return "Your organization has no expense policy on file."
    if not out["categories"]:
        return "No matching expense category was found in the expense policy."
    lines = [f"Expense limits ({out['document_code']} v{out['version']}):"]
    lines += [f"- {c['category']}: {c['rendered_limit']}" for c in out["categories"]]
    return "\n".join(lines)


def _profile_summary(out: dict[str, Any]) -> str:
    department = out["department"] or "none"
    roles = ", ".join(out["roles"]) or "none"
    return f"{out['full_name']} ({out['email']}), department: {department}, roles: {roles}."


def _search_summary(out: dict[str, Any]) -> str:
    answer = out.get("answer")
    return answer if out["status"] == "answered" and answer else ABSTAIN_REPLY


_SUMMARIES: dict[str, Callable[[dict[str, Any]], str]] = {
    "search_knowledge_base": _search_summary,
    "get_policy_requirements": _policy_summary,
    "get_employee_profile": _profile_summary,
}


def _summary(tool: str, out: dict[str, Any]) -> str:
    formatter = _SUMMARIES.get(tool)
    if formatter is not None:
        return formatter(out)
    message = out.get("message")
    return message if isinstance(message, str) and message else f"Done: {tool}."


def _completed_summaries(state: AgentState) -> list[str]:
    results = state.get("step_results", {})
    return [
        _summary(step["tool"], results[step["id"]]["output"])
        for step in state.get("plan", [])
        if step["id"] in results
    ]


def _citations(state: AgentState) -> list[dict[str, Any]]:
    results = state.get("step_results", {})
    return [
        citation
        for step in state.get("plan", [])
        if step["tool"] == "search_knowledge_base" and step["id"] in results
        for citation in results[step["id"]]["output"].get("citations", [])
    ]


# -- nodes ---------------------------------------------------------------------------------------


def _plan_workflow(deps: AgentDeps) -> Node:
    async def plan_workflow(state: AgentState) -> dict[str, Any]:
        result = await asyncio.to_thread(deps.planner.plan, query_of(state), deps.registry)
        usage = {"prompt": result.prompt_tokens, "completion": result.completion_tokens}
        if not result.accepted:
            return {**_failed(PLAN_REJECTED_REPLY), "usage": usage}
        modes = {_EXPENSE_TOOLS[s.tool] for s in result.steps if s.tool in _EXPENSE_TOOLS}
        if modes and deps.reimbursements is not None:
            mode = "submit" if "submit" in modes else "check"
            return {"reimbursement": {"mode": mode}, "usage": usage}
        return {
            "plan": [step.to_state() for step in result.steps],
            "next_step": 0,
            "step_results": {},
            "approvals": {},
            "usage": usage,
        }

    return plan_workflow


def _run_step(deps: AgentDeps) -> Node:
    async def run_step(state: AgentState) -> dict[str, Any]:
        step = state["plan"][state["next_step"]]
        try:
            ctx = await tool_context(deps, state)
        except LostAccess:
            return _failed(LOST_ACCESS_REPLY)
        for attempt in range(1, deps.tool_attempts + 1):
            try:
                out = await deps.registry.invoke(step["tool"], step["args"], ctx)
                break
            except ToolError as exc:
                if not exc.recoverable or attempt == deps.tool_attempts:
                    done = _completed_summaries(state)
                    stop = f"I couldn't finish your request: the step '{step['tool']}' failed."
                    return _failed("\n\n".join([*done, stop]))
                await asyncio.sleep(deps.tool_retry_backoff_s * attempt)
        results = {
            **state.get("step_results", {}),
            step["id"]: {"tool": step["tool"], "output": out.model_dump(mode="json")},
        }
        return {"step_results": results, "next_step": state["next_step"] + 1}

    return run_step


async def approval_gate(state: AgentState) -> dict[str, Any]:
    """Pause until a human decides. The runner records the approval and resumes with
    `{"decision": "approved" | "rejected"}`; anything else counts as a rejection."""
    step = state["plan"][state["next_step"]]
    decision = interrupt({"step_id": step["id"], "tool": step["tool"], "args": step["args"]})
    approved = isinstance(decision, dict) and decision.get("decision") == "approved"
    approvals = {**state.get("approvals", {}), step["id"]: "approved" if approved else "rejected"}
    if approved:
        return {"approvals": approvals}
    return {"approvals": approvals, "reply": REJECTED_REPLY, "status": "rejected", "citations": []}


def _needs_approval(state: AgentState) -> bool:
    step = state["plan"][state["next_step"]]
    return bool(
        step["risk"] == "sensitive" and state.get("approvals", {}).get(step["id"]) != "approved"
    )


async def finish(state: AgentState) -> dict[str, Any]:
    return {
        "reply": "\n\n".join(_completed_summaries(state)),
        "status": "completed",
        "citations": _citations(state),
    }


async def step_limit(state: AgentState) -> dict[str, Any]:
    return _failed(STEP_LIMIT_REPLY)


def _intake_text(state: AgentState) -> str:
    earlier = [h["content"] for h in state.get("history", []) if h.get("role") == "user"]
    return "\n".join([*earlier[-_INTAKE_USER_TURNS:], state["message"]])


def _reimbursement_intake(deps: AgentDeps) -> Node:
    async def reimbursement_intake(state: AgentState) -> dict[str, Any]:
        assert deps.reimbursements is not None
        mode = state["reimbursement"]["mode"]
        try:
            ctx = await tool_context(deps, state)
        except LostAccess:
            return _failed(LOST_ACCESS_REPLY)
        if not ctx.actor.can("workflow:start"):
            return _failed(LOST_ACCESS_REPLY)
        result = await intake(
            deps.session_factory,
            deps.reimbursements,
            org_id=ctx.actor.org_id,
            user_id=ctx.actor.user_id,
            message=_intake_text(state),
            mode=mode,
            run_id=uuid.UUID(state["run_id"]) if state.get("run_id") else None,
            receipt_text=state.get("receipt_text"),
        )
        if result.kind != "awaiting_approval":
            status = {
                "incomplete": "clarification_needed",
                "rules_failed": "rejected" if mode == "submit" else "completed",
                "checked": "completed",
                "no_policy": "failed",
            }[result.kind]
            return {"reply": result.reply, "status": status, "citations": []}
        return {
            "reimbursement": {
                "mode": mode,
                "request_id": str(result.request_id),
                "approval": result.approval,
                "intake_reply": result.reply,
            }
        }

    return reimbursement_intake


async def _settle_request(
    deps: AgentDeps, state: AgentState, target: ReimbursementStatus, actor: str | None, reason: str
) -> None:
    """Apply the approver's decision to the request. A resumed gate that already applied it
    (crash after the transition) finds the request moved on and leaves it alone."""
    request_id = uuid.UUID(state["reimbursement"]["request_id"])
    async with deps.session_factory() as session:
        repo = ReimbursementRepository(session, uuid.UUID(state["org_id"]))
        request = await repo.require(request_id)
        if request.status != ReimbursementStatus.PENDING_APPROVAL:
            return
        values: dict[str, Any] = {}
        if target is ReimbursementStatus.APPROVED and actor is not None:
            values = {"approved_by": uuid.UUID(actor), "approved_at": datetime.now(UTC)}
        await transition(
            repo,
            request,
            target,
            actor_user_id=uuid.UUID(actor) if actor else None,
            reason=reason,
            values=values,
        )
        await session.commit()


def _reimbursement_gate(deps: AgentDeps) -> Node:
    async def reimbursement_gate(state: AgentState) -> dict[str, Any]:
        info = state["reimbursement"]
        decision = interrupt(
            {
                "step_id": "reimbursement",
                "tool": "create_reimbursement_request",
                "args": info["approval"],
                "reply": info["intake_reply"],
            }
        )
        decision = decision if isinstance(decision, dict) else {}
        approved = decision.get("decision") == "approved"
        expired = bool(decision.get("expired"))
        decided_by = decision.get("decided_by")
        if approved:
            await _settle_request(deps, state, ReimbursementStatus.APPROVED, decided_by, "approved")
            return {"approvals": {"reimbursement": "approved"}}
        reason = "approval_expired" if expired else "approval_rejected"
        await _settle_request(deps, state, ReimbursementStatus.REJECTED, decided_by, reason)
        reply = REIMBURSEMENT_EXPIRED_REPLY if expired else REIMBURSEMENT_REJECTED_REPLY
        return {
            "approvals": {"reimbursement": "rejected"},
            "reply": reply,
            "status": "rejected",
            "citations": [],
        }

    return reimbursement_gate


def _reimbursement_submit(deps: AgentDeps) -> Node:
    async def reimbursement_submit(state: AgentState) -> dict[str, Any]:
        assert deps.reimbursements is not None
        r = deps.reimbursements
        result = await submit(
            deps.session_factory,
            r.erp,
            org_id=uuid.UUID(state["org_id"]),
            request_id=uuid.UUID(state["reimbursement"]["request_id"]),
            policy=r.submission,
            sleep=r.sleep,
        )
        if result.outcome == "completed":
            reply = (
                f"Approved and submitted. The ERP reference is {result.erp_id}. "
                "You will be reimbursed in the next payment run."
            )
            return {"reply": reply, "status": "completed", "citations": []}
        if result.outcome == "deferred":
            reply = (
                "Your request was approved. The ERP is temporarily unavailable, so the "
                "submission will be retried automatically; it is saved and will never be "
                "submitted twice."
            )
            return {"reply": reply, "status": "completed", "citations": []}
        if result.outcome == "failed":
            reply = (
                "Your request was approved, but the ERP did not accept the submission "
                f"after {result.attempts} attempt(s). It is saved and can be resumed from your "
                "reimbursements; it will never be submitted twice."
            )
            return _failed(reply)
        return {
            "reply": "Your request is already being submitted by another process.",
            "status": "completed",
            "citations": [],
        }

    return reimbursement_submit


def _after_plan(deps: AgentDeps) -> Callable[[AgentState], str]:
    generic = _next(deps)

    def route(state: AgentState) -> str:
        if not state.get("status") and state.get("reimbursement"):
            return "reimbursement_intake"
        return generic(state)

    return route


def _end_or(target: str) -> Callable[[AgentState], str]:
    def route(state: AgentState) -> str:
        return END if state.get("status") else target

    return route


def _next(deps: AgentDeps) -> Callable[[AgentState], str]:
    def route(state: AgentState) -> str:
        if state.get("status"):
            return END  # a node already ended the run (rejected plan or failed step)
        if state["next_step"] >= len(state["plan"]):
            return "finish"
        if state.get("steps_taken", 0) >= deps.max_steps:
            return "step_limit"
        return "approval_gate" if _needs_approval(state) else "run_step"

    return route


def build_workflow_subgraph(deps: AgentDeps) -> CompiledStateGraph[Any, Any, Any, Any]:
    g = StateGraph(AgentState)
    add_node(g, deps, "plan_workflow", _plan_workflow(deps))
    add_node(g, deps, "approval_gate", approval_gate)
    add_node(g, deps, "run_step", _run_step(deps))
    add_node(g, deps, "finish", finish)
    add_node(g, deps, "reimbursement_intake", _reimbursement_intake(deps))
    add_node(g, deps, "reimbursement_gate", _reimbursement_gate(deps))
    add_node(g, deps, "reimbursement_submit", _reimbursement_submit(deps))
    g.add_node("step_limit", step_limit)
    g.add_edge(START, "plan_workflow")
    destinations = ["approval_gate", "run_step", "finish", "step_limit", END]
    g.add_conditional_edges(
        "plan_workflow", _after_plan(deps), [*destinations, "reimbursement_intake"]
    )
    for node in ("approval_gate", "run_step"):
        g.add_conditional_edges(node, _next(deps), destinations)
    g.add_conditional_edges(
        "reimbursement_intake", _end_or("reimbursement_gate"), ["reimbursement_gate", END]
    )
    g.add_conditional_edges(
        "reimbursement_gate", _end_or("reimbursement_submit"), ["reimbursement_submit", END]
    )
    g.add_edge("reimbursement_submit", END)
    g.add_edge("finish", END)
    g.add_edge("step_limit", END)
    return g.compile()
