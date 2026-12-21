"""Builds the production agent graph from settings (the API's only way to get one)."""

from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.graph import AgentDeps, build_agent_graph
from nexusai.agents.intent import IntentClassifier
from nexusai.agents.planner import WorkflowPlanner
from nexusai.agents.tools.builtin import build_tool_registry
from nexusai.core.config import Settings
from nexusai.llm.gemini import GeminiClient
from nexusai.services.answers import AnswerService


def build_production_graph(
    settings: Settings,
    *,
    answer_service: AnswerService,
    session_factory: async_sessionmaker[AsyncSession],
    checkpointer: BaseCheckpointSaver[str],
) -> CompiledStateGraph[Any, Any, Any, Any]:
    if not settings.gemini_api_key:
        raise ValueError("GEMINI_API_KEY is required for the agent")
    llm = GeminiClient(api_key=settings.gemini_api_key, model=settings.gemini_model)
    deps = AgentDeps(
        registry=build_tool_registry(answer_service=answer_service),
        classifier=IntentClassifier(llm),
        planner=WorkflowPlanner(llm),
        session_factory=session_factory,
    )
    return build_agent_graph(deps, checkpointer=checkpointer)
