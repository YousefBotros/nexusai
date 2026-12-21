"""The workflow subgraph (ADR-0010 decision 1): plan_workflow -> execute_steps.

Placeholder until P4-05 adds the planner and executor.
"""

from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from nexusai.agents.graph import AgentDeps, counted
from nexusai.agents.state import AgentState

WORKFLOW_UNAVAILABLE_REPLY = "I can't carry out actions yet."


def build_workflow_subgraph(deps: AgentDeps) -> CompiledStateGraph[Any, Any, Any, Any]:
    async def plan_workflow(state: AgentState) -> dict[str, Any]:
        return {"reply": WORKFLOW_UNAVAILABLE_REPLY, "status": "failed", "citations": []}

    g = StateGraph(AgentState)
    g.add_node("plan_workflow", counted(plan_workflow))
    g.add_edge(START, "plan_workflow")
    g.add_edge("plan_workflow", END)
    return g.compile()
