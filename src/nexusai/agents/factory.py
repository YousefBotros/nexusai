"""Builds the production agent from settings (the API's only way to get one)."""

from datetime import timedelta

from langgraph.checkpoint.base import BaseCheckpointSaver
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.checkpoint import open_checkpointer
from nexusai.agents.graph import AgentDeps, build_agent_graph
from nexusai.agents.intent import IntentClassifier
from nexusai.agents.memory import ConversationMemory
from nexusai.agents.planner import WorkflowPlanner
from nexusai.agents.tools.builtin import build_tool_registry
from nexusai.core.config import Settings, get_settings
from nexusai.db.session import create_engine, create_session_factory
from nexusai.integrations.erp import ErpClient, HttpErpClient
from nexusai.llm.base import LLMClient
from nexusai.llm.gemini import GeminiClient
from nexusai.rag.rewrite import QueryRewriter
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.answers import AnswerService, build_answer_service
from nexusai.workflows.extraction import ExpenseExtractor
from nexusai.workflows.intake import ReimbursementDeps
from nexusai.workflows.submission import SubmissionPolicy, recover_stalled


def build_agent_deps(
    settings: Settings,
    *,
    llm: LLMClient,
    answer_service: AnswerService,
    session_factory: async_sessionmaker[AsyncSession],
    erp: ErpClient,
) -> AgentDeps:
    """The agent's parts. Shared by the API and the agent evaluation (P7-04), which passes a
    paced model and an in-process ERP, so both measure the same wiring."""
    return AgentDeps(
        registry=build_tool_registry(answer_service=answer_service),
        classifier=IntentClassifier(llm),
        planner=WorkflowPlanner(llm),
        session_factory=session_factory,
        rewriter=QueryRewriter(llm),
        reimbursements=ReimbursementDeps(
            extractor_for=lambda categories: ExpenseExtractor(llm, categories=categories),
            erp=erp,
            submission=SubmissionPolicy(
                max_attempts=settings.erp_max_attempts,
                retry_base_s=settings.erp_retry_base_seconds,
            ),
        ),
    )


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
    deps = build_agent_deps(
        settings,
        llm=llm,
        answer_service=answer_service,
        session_factory=session_factory,
        erp=HttpErpClient(
            settings.erp_base_url,
            settings.erp_api_key,
            timeout_s=settings.erp_timeout_seconds,
        ),
    )
    graph = build_agent_graph(deps, checkpointer=checkpointer)
    return AgentRunService(
        graph,
        session_factory,
        memory=ConversationMemory(llm),
        approval_ttl=timedelta(hours=settings.approval_ttl_hours),
    )


async def expire_stale_approvals(settings: Settings | None = None) -> int:
    """One pass of the approval expiry sweep (run every few minutes by Celery beat): settles
    pending approvals past their deadline and resumes their runs as rejected. Builds the agent
    the same way the API does; returns 0 without doing anything when the agent is not configured.
    """
    settings = settings or get_settings()
    answer_service = build_answer_service(settings)
    if answer_service is None:
        return 0
    engine = create_engine(settings)
    try:
        async with open_checkpointer(settings) as checkpointer:
            service = build_agent_run_service(
                settings,
                answer_service=answer_service,
                session_factory=create_session_factory(engine),
                checkpointer=checkpointer,
            )
            return await service.expire_stale()
    finally:
        await engine.dispose()


async def recover_stalled_submissions(settings: Settings | None = None) -> int:
    """One pass of the stalled-submission sweep (Celery beat): carries on reimbursements whose
    worker died mid-submission. Needs only the database and the ERP, not the agent."""
    settings = settings or get_settings()
    engine = create_engine(settings)
    try:
        results = await recover_stalled(
            create_session_factory(engine),
            HttpErpClient(
                settings.erp_base_url,
                settings.erp_api_key,
                timeout_s=settings.erp_timeout_seconds,
            ),
            policy=SubmissionPolicy(
                max_attempts=settings.erp_max_attempts,
                retry_base_s=settings.erp_retry_base_seconds,
            ),
            stalled_after=timedelta(minutes=settings.erp_stalled_after_minutes),
        )
        return len(results)
    finally:
        await engine.dispose()
