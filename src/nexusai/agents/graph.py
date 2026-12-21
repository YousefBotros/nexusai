"""The agent graph (ADR-0010 decision 1).

guard_input -> contextualize -> classify_intent
            -> {rag_answer | workflow | chit_chat | refuse | clarify} -> validate_output -> respond

`contextualize` (P4-08) turns a follow-up into a standalone `query` using the conversation
history; every later node works on that query, and the original `message` is kept for storage.

Only two kinds of text reach the user: fixed replies written here, and answers that came through
the citation-verified Phase 3 pipeline (via the audited `search_knowledge_base` tool). Every
branch is chosen from a validated value, never from free model text.
"""

import asyncio
import time
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any, Protocol

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Checkpointer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.intent import IntentClassifier
from nexusai.agents.memory import turns_from_state
from nexusai.agents.planner import WorkflowPlanner
from nexusai.agents.state import FINAL_STATUSES, AgentState
from nexusai.agents.tools.errors import ToolError
from nexusai.agents.tools.registry import ToolContext, ToolRegistry
from nexusai.core.exceptions import InputRejectedError
from nexusai.db.models.agent import StepStatus, WorkflowStep
from nexusai.rag.rewrite import QueryRewriter
from nexusai.services.answers import ABSTAIN_MESSAGE
from nexusai.services.documents import find_actor
from nexusai.services.guardrails import Guardrails
from nexusai.workflows.intake import ReimbursementDeps

DEFAULT_MAX_STEPS = 25
MAX_REPLY_CHARS = 8000

CHIT_CHAT_REPLY = (
    "Hello! I'm NexusAI. I can answer questions about your company's documents and help with "
    "expense reimbursements."
)
REFUSAL_REPLY = (
    "I can't help with that. I can answer questions about your company's documents and help "
    "with expense reimbursements."
)
CLARIFY_REPLY = (
    "I'm not sure what you need. Could you rephrase? For example, ask about a company policy, "
    "or ask me to check or submit an expense."
)
ABSTAIN_REPLY = ABSTAIN_MESSAGE
INPUT_REFUSAL_REPLY = "I can't process that request. Please rephrase it as a question or task."
OUTPUT_BLOCKED_REPLY = "I can't share that response. Please rephrase your request."
FAILURE_REPLY = "Something went wrong while handling your request. Please try again later."
STEP_LIMIT_REPLY = "Your request needed more steps than allowed, so I stopped. Please simplify it."
LOST_ACCESS_REPLY = "Your account can no longer use the assistant."


class Node(Protocol):
    """A graph node. The parameter must be named `state` to match LangGraph's node protocol."""

    def __call__(self, state: AgentState) -> Awaitable[dict[str, Any]]: ...


@dataclass(frozen=True)
class AgentDeps:
    registry: ToolRegistry
    classifier: IntentClassifier
    planner: WorkflowPlanner
    session_factory: async_sessionmaker[AsyncSession]
    # Resolves follow-ups against history; None means messages are used as they are.
    rewriter: QueryRewriter | None = None
    max_steps: int = DEFAULT_MAX_STEPS
    # A recoverable tool error is retried; the backoff grows linearly with the attempt number.
    tool_attempts: int = 2
    tool_retry_backoff_s: float = 0.5
    # The reimbursement path (P6-05). None only in tests of the generic step machinery, where
    # the two expense tools stay the Phase 4 stubs.
    reimbursements: ReimbursementDeps | None = None


class LostAccess(Exception):
    """The run's user or organization was deactivated after the run started."""


async def tool_context(deps: AgentDeps, state: AgentState) -> ToolContext:
    """Identity for tools: ids from server-set state, roles re-read from Postgres (D2)."""
    async with deps.session_factory() as session:
        actor = await find_actor(
            session, org_id=uuid.UUID(state["org_id"]), user_id=uuid.UUID(state["user_id"])
        )
    if actor is None:
        raise LostAccess()
    return ToolContext(
        actor=actor, request_id=state.get("request_id"), session_factory=deps.session_factory
    )


# Update keys copied into a step's summary: routing decisions and outcomes, never content.
_SUMMARY_KEYS = ("route", "intent", "status", "rewritten")


def _step_summary(name: str, state: AgentState, update: dict[str, Any]) -> dict[str, Any]:
    summary = {k: update[k] for k in _SUMMARY_KEYS if k in update}
    if "plan" in update:
        summary["planned_steps"] = len(update["plan"])
    if name == "approval_gate":
        step_id = state["plan"][state["next_step"]]["id"]
        summary["decision"] = update.get("approvals", {}).get(step_id)
    return summary


def _step_tool(name: str, state: AgentState) -> str | None:
    if name in ("run_step", "approval_gate"):
        tool: str = state["plan"][state["next_step"]]["tool"]
        return tool
    if name.startswith("reimbursement_"):
        mode = state.get("reimbursement", {}).get("mode")
        return "validate_expense" if mode == "check" else "create_reimbursement_request"
    return "search_knowledge_base" if name == "rag_answer" else None


async def _record_step(
    deps: AgentDeps,
    name: str,
    state: AgentState,
    update: dict[str, Any],
    usage: dict[str, int | None],
    seq: int,
    duration_ms: int,
) -> None:
    row = WorkflowStep(
        org_id=uuid.UUID(state["org_id"]),
        run_id=uuid.UUID(state["run_id"]),
        seq=seq,
        node=name,
        tool=_step_tool(name, state),
        status=StepStatus.FAILED if update.get("status") == "failed" else StepStatus.OK,
        summary=_step_summary(name, state, update),
        duration_ms=duration_ms,
        prompt_tokens=usage.get("prompt"),
        completion_tokens=usage.get("completion"),
    )
    async with deps.session_factory() as session:
        session.add(row)
        await session.commit()


def counted(deps: AgentDeps, name: str, node: Node) -> Node:
    """Wrap a node so every execution adds one to `steps_taken` (ADR-0010 decision 6) and, in a
    persisted run, writes one `workflow_steps` row. A node that pauses with `interrupt` raises
    before this records anything, so a resumed node is recorded once, when it completes."""

    async def wrapper(state: AgentState) -> dict[str, Any]:
        started = time.perf_counter()
        update = await node(state)
        usage = update.pop("usage", {})
        seq = state.get("steps_taken", 0) + 1
        if state.get("run_id"):
            duration_ms = int((time.perf_counter() - started) * 1000)
            await _record_step(deps, name, state, update, usage, seq, duration_ms)
        return {**update, "steps_taken": seq}

    return wrapper


def add_node(g: StateGraph[AgentState], deps: AgentDeps, name: str, node: Node) -> None:
    g.add_node(name, counted(deps, name, node))


def fixed(reply: str, status: str) -> Node:
    async def node(state: AgentState) -> dict[str, Any]:
        return {"reply": reply, "status": status, "citations": []}

    return node


def _rag_answer(deps: AgentDeps) -> Node:
    async def rag_answer(state: AgentState) -> dict[str, Any]:
        try:
            ctx = await tool_context(deps, state)
            out = await deps.registry.invoke(
                "search_knowledge_base", {"question": query_of(state)}, ctx
            )
        except LostAccess:
            return {"reply": LOST_ACCESS_REPLY, "status": "failed", "citations": []}
        except ToolError:
            return {"reply": FAILURE_REPLY, "status": "failed", "citations": []}
        result = out.model_dump(mode="json")
        if result["status"] != "answered" or not result["answer"]:
            return {"reply": ABSTAIN_REPLY, "status": "abstained", "citations": []}
        return {"reply": result["answer"], "status": "completed", "citations": result["citations"]}

    return rag_answer


def _classify_intent(deps: AgentDeps) -> Node:
    async def classify_intent(state: AgentState) -> dict[str, Any]:
        # The classifier calls the model synchronously: keep it off the event loop.
        c = await asyncio.to_thread(deps.classifier.classify, query_of(state))
        return {
            "route": c.route,
            "intent": c.intent,
            "confidence": c.confidence,
            "usage": {"prompt": c.prompt_tokens, "completion": c.completion_tokens},
        }

    return classify_intent


def query_of(state: AgentState) -> str:
    return state.get("query") or state["message"]


def _contextualize(deps: AgentDeps) -> Node:
    async def contextualize(state: AgentState) -> dict[str, Any]:
        history = state.get("history") or []
        if deps.rewriter is None or not history:
            return {"query": state["message"], "rewritten": False}
        result = await asyncio.to_thread(
            deps.rewriter.rewrite, state["message"], turns_from_state(history)
        )
        # The rewriter falls back to the original message on any failure.
        return {"query": result.query or state["message"], "rewritten": result.rewritten}

    return contextualize


def _guard_input(deps: AgentDeps) -> Node:
    async def guard_input(state: AgentState) -> dict[str, Any]:
        """P5-06: refuse malformed or injection-like messages; redact PII from the rest, so it
        never reaches the model, the planner or the conversation memory."""
        try:
            message = await Guardrails(deps.session_factory).check_input(
                state.get("message", ""), **_who(state), source="agent.input"
            )
        except InputRejectedError:
            return {
                "input_blocked": True,
                "reply": INPUT_REFUSAL_REPLY,
                "status": "refused",
                "citations": [],
            }
        return {"input_blocked": False, "message": message}

    return guard_input


def _after_guard(state: AgentState) -> str:
    return "validate_output" if state.get("input_blocked") else "contextualize"


def make_validate_output(deps: AgentDeps) -> Node:
    async def validate_output(state: AgentState) -> dict[str, Any]:
        """Last line of defence: a malformed final state becomes a plain failure message; a
        reply that carries prompt delimiters or injection text is withheld (P5-06); high-risk
        identifiers are redacted."""
        reply = state.get("reply")
        status = state.get("status")
        if not isinstance(reply, str) or not reply.strip() or status not in FINAL_STATUSES:
            return {"reply": FAILURE_REPLY, "status": "failed", "citations": []}
        checked = await Guardrails(deps.session_factory).check_output(
            reply, **_who(state), source="agent.output"
        )
        if checked is None:
            return {"reply": OUTPUT_BLOCKED_REPLY, "status": "refused", "citations": []}
        if len(checked) > MAX_REPLY_CHARS:
            checked = checked[:MAX_REPLY_CHARS]
        return {"reply": checked} if checked != reply else {}

    return validate_output


def _who(state: AgentState) -> dict[str, Any]:
    return {
        "org_id": state["org_id"],
        "user_id": state["user_id"],
        "request_id": state.get("request_id"),
    }


async def respond(state: AgentState) -> dict[str, Any]:
    return {}


def _route(state: AgentState) -> str:
    return state["route"]


def build_agent_graph(
    deps: AgentDeps, *, checkpointer: Checkpointer = None
) -> CompiledStateGraph[Any, Any, Any, Any]:
    # Imported here: the workflow module builds on the helpers above.
    from nexusai.agents.workflow import build_workflow_subgraph

    g = StateGraph(AgentState)
    add_node(g, deps, "guard_input", _guard_input(deps))
    add_node(g, deps, "contextualize", _contextualize(deps))
    add_node(g, deps, "classify_intent", _classify_intent(deps))
    add_node(g, deps, "rag_answer", _rag_answer(deps))
    g.add_node("workflow", build_workflow_subgraph(deps))
    add_node(g, deps, "chit_chat", fixed(CHIT_CHAT_REPLY, "completed"))
    add_node(g, deps, "refuse", fixed(REFUSAL_REPLY, "refused"))
    add_node(g, deps, "clarify", fixed(CLARIFY_REPLY, "clarification_needed"))
    add_node(g, deps, "validate_output", make_validate_output(deps))
    g.add_node("respond", respond)

    g.add_edge(START, "guard_input")
    g.add_conditional_edges("guard_input", _after_guard, ["contextualize", "validate_output"])
    g.add_edge("contextualize", "classify_intent")
    g.add_conditional_edges(
        "classify_intent",
        _route,
        ["rag_answer", "workflow", "chit_chat", "refuse", "clarify"],
    )
    for branch in ("rag_answer", "workflow", "chit_chat", "refuse", "clarify"):
        g.add_edge(branch, "validate_output")
    g.add_edge("validate_output", "respond")
    g.add_edge("respond", END)
    return g.compile(checkpointer=checkpointer)
