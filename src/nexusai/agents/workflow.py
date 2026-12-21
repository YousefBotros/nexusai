"""The workflow subgraph (ADR-0010 decisions 1, 4 and 6; ADR-0011 decision 4).

plan_workflow -> (approval_gate? -> run_step)* -> finish

The validated plan lives in state and `run_step` executes exactly one step per pass, routing back
through `_next` each time. That keeps execution resumable from a checkpoint after any step. A
`sensitive` step first passes `approval_gate`, which pauses the run with `interrupt`; because the
gate is its own node, resuming re-runs only the gate, never a step that already finished.

The final reply is composed here from the tools' typed outputs, never from model text.
"""

import asyncio
from collections.abc import Callable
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

REJECTED_REPLY = "Your request was not approved, so that step was not carried out."
PLAN_REJECTED_REPLY = (
    "I couldn't work out a safe way to do that, so nothing was done. Could you rephrase the "
    "request?"
)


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
        result = deps.planner.plan(query_of(state), deps.registry)
        usage = {"prompt": result.prompt_tokens, "completion": result.completion_tokens}
        if not result.accepted:
            return {**_failed(PLAN_REJECTED_REPLY), "usage": usage}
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
    g.add_node("step_limit", step_limit)
    g.add_edge(START, "plan_workflow")
    destinations = ["approval_gate", "run_step", "finish", "step_limit", END]
    for node in ("plan_workflow", "approval_gate", "run_step"):
        g.add_conditional_edges(node, _next(deps), destinations)
    g.add_edge("finish", END)
    g.add_edge("step_limit", END)
    return g.compile()
