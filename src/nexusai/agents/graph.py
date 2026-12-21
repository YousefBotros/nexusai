"""The agent graph (ADR-0010 decision 1).

guard_input -> classify_intent -> {rag_answer | workflow | chit_chat | refuse | clarify}
            -> validate_output -> respond

Only two kinds of text reach the user: fixed replies written here, and answers that came through
the citation-verified Phase 3 pipeline (via the audited `search_knowledge_base` tool). Every
branch is chosen from a validated value, never from free model text.
"""

import uuid
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any, Protocol

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Checkpointer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.intent import IntentClassifier
from nexusai.agents.planner import WorkflowPlanner
from nexusai.agents.state import FINAL_STATUSES, AgentState
from nexusai.agents.tools.errors import ToolError
from nexusai.agents.tools.registry import ToolContext, ToolRegistry
from nexusai.services.documents import find_actor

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
ABSTAIN_REPLY = "I couldn't find an answer to that in the documents you can access."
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
    max_steps: int = DEFAULT_MAX_STEPS
    # A recoverable tool error is retried; the backoff grows linearly with the attempt number.
    tool_attempts: int = 2
    tool_retry_backoff_s: float = 0.5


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


def counted(node: Node) -> Node:
    """Wrap a node so every execution adds one to `steps_taken` (ADR-0010 decision 6)."""

    async def wrapper(state: AgentState) -> dict[str, Any]:
        update = await node(state)
        return {**update, "steps_taken": state.get("steps_taken", 0) + 1}

    return wrapper


def fixed(reply: str, status: str) -> Node:
    async def node(state: AgentState) -> dict[str, Any]:
        return {"reply": reply, "status": status, "citations": []}

    return node


def _rag_answer(deps: AgentDeps) -> Node:
    async def rag_answer(state: AgentState) -> dict[str, Any]:
        try:
            ctx = await tool_context(deps, state)
            out = await deps.registry.invoke(
                "search_knowledge_base", {"question": state["message"]}, ctx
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
        c = deps.classifier.classify(state["message"])
        return {"route": c.route, "intent": c.intent, "confidence": c.confidence}

    return classify_intent


async def guard_input(state: AgentState) -> dict[str, Any]:
    """Pass-through until P5-06 adds input guardrails."""
    return {}


async def validate_output(state: AgentState) -> dict[str, Any]:
    """Last line of defence: a malformed final state becomes a plain failure message."""
    reply = state.get("reply")
    status = state.get("status")
    if not isinstance(reply, str) or not reply.strip() or status not in FINAL_STATUSES:
        return {"reply": FAILURE_REPLY, "status": "failed", "citations": []}
    if len(reply) > MAX_REPLY_CHARS:
        return {"reply": reply[:MAX_REPLY_CHARS]}
    return {}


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
    g.add_node("guard_input", counted(guard_input))
    g.add_node("classify_intent", counted(_classify_intent(deps)))
    g.add_node("rag_answer", counted(_rag_answer(deps)))
    g.add_node("workflow", build_workflow_subgraph(deps))
    g.add_node("chit_chat", counted(fixed(CHIT_CHAT_REPLY, "completed")))
    g.add_node("refuse", counted(fixed(REFUSAL_REPLY, "refused")))
    g.add_node("clarify", counted(fixed(CLARIFY_REPLY, "clarification_needed")))
    g.add_node("validate_output", counted(validate_output))
    g.add_node("respond", respond)

    g.add_edge(START, "guard_input")
    g.add_edge("guard_input", "classify_intent")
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
