"""Builds the production agent from settings (the API's only way to get one)."""

from langgraph.checkpoint.base import BaseCheckpointSaver
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.graph import AgentDeps, build_agent_graph
from nexusai.agents.intent import IntentClassifier
from nexusai.agents.memory import ConversationMemory
from nexusai.agents.planner import WorkflowPlanner
from nexusai.agents.tools.builtin import build_tool_registry
from nexusai.core.config import Settings
from nexusai.llm.gemini import GeminiClient
from nexusai.rag.rewrite import QueryRewriter
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.answers import AnswerService


def build_agent_run_service(
    settings: Settings,
    *,
    answer_service: AnswerService,
    session_factory: async_sessionmaker[AsyncSession],
    checkpointer: BaseCheckpointSaver[str],
) -> AgentRunService:
    if not settings.gemini_api_key:
        raise ValueError("GEMINI_API_KEY is required for the agent")
    llm = GeminiClient(api_key=settings.gemini_api_key, model=settings.gemini_model)
    deps = AgentDeps(
        registry=build_tool_registry(answer_service=answer_service),
        classifier=IntentClassifier(llm),
        planner=WorkflowPlanner(llm),
        session_factory=session_factory,
        rewriter=QueryRewriter(llm),
    )
    graph = build_agent_graph(deps, checkpointer=checkpointer)
    return AgentRunService(graph, session_factory, memory=ConversationMemory(llm))
