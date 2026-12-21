"""The API as the load test runs it (P7-07): the production app, database, auth, rate-limit
code, guardrails, scope resolution, agent graph and approval path, with the two outside
providers replaced:

- the model is `ScriptedModel`: valid JSON for each prompt, with an optional blocking delay
  (`LOAD_MODEL_LATENCY_MS`) standing in for a provider call, which is synchronous in production;
- the retriever is `SyntheticRetriever`: chunks for documents in the caller's scope, with an
  optional blocking delay (`LOAD_SEARCH_LATENCY_MS`) for the embedding call and vector search;
- the ERP is the in-memory evaluation ERP.

    uvicorn tests.load.stack:create_load_app --factory --port 8300

Settings come from the environment like the real API; point DATABASE_URL at a scratch database
seeded by `python -m tests.load.seed`.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import date, timedelta

from fastapi import FastAPI
from langgraph.checkpoint.memory import InMemorySaver

from nexusai.agents.factory import build_agent_deps
from nexusai.agents.graph import build_agent_graph
from nexusai.api.app import create_app
from nexusai.core.config import get_settings
from nexusai.db.models.usage import UsageOperation
from nexusai.evaluation.agent_eval import EvaluationErp
from nexusai.llm.base import LLMResponse
from nexusai.observability.usage import record_usage
from nexusai.rag.dense import RetrievedChunk
from nexusai.rag.scope import RetrievalScope
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.answers import AnswerService

_CHUNK_ID = re.compile(r'<excerpt chunk_id="([^"]+)"')
_AMOUNT = re.compile(r"(\d+(?:\.\d+)?) USD")


def _delay(variable: str) -> float:
    return float(os.environ.get(variable, "0")) / 1000


def _fields(**values: str) -> str:
    return json.dumps({"fields": {k: {"value": v, "confidence": 0.95} for k, v in values.items()}})


PRICED_AS = "gemini-3.5-flash-lite"


class ScriptedModel:
    """Answers by prompt. Keeps no record of calls, so memory stays flat under load."""

    model = "load-scripted"

    def __init__(self) -> None:
        self._latency = _delay("LOAD_MODEL_LATENCY_MS")

    def complete(self, *, system: str, user: str, json_mode: bool, timeout_s: float) -> LLMResponse:
        if self._latency:
            time.sleep(self._latency)  # blocking, like the production provider clients
        text = self._reply(system, user)
        # Report usage the way the real client does, priced as the default generator, so the cost
        # metrics and llm_usage rows fill under load (P8-04). Tokens are estimated at 4 chars each.
        record_usage(
            "gemini",
            PRICED_AS,
            UsageOperation.GENERATE,
            input_tokens=(len(system) + len(user)) // 4,
            output_tokens=len(text) // 4,
        )
        return LLMResponse(text=text, model=self.model)

    def _reply(self, system: str, user: str) -> str:
        if "You classify one message" in system:
            workflow = "expense" in user.lower()
            intent = "workflow_request" if workflow else "knowledge_question"
            return json.dumps({"intent": intent, "confidence": 0.95})
        if "You plan how NexusAI" in system:
            step = {"id": "s1", "tool": "create_reimbursement_request", "args": {}}
            return json.dumps({"steps": [{**step, "depends_on": []}]})
        if "You extract the details of one expense" in system:
            amount = _AMOUNT.search(user)
            return _fields(
                category="Meals while travelling",
                amount=amount.group(1) if amount else "20",
                currency="USD",
                expense_date=(date.today() - timedelta(days=2)).isoformat(),
                quantity="1",
                description="Travel meal",
            )
        if "You answer a question using only the document excerpts" in system:
            chunk = _CHUNK_ID.search(user)
            if chunk is None:
                return json.dumps({"claims": [], "insufficient": True})
            claim = {"text": "Policy text answers this.", "citations": [{"chunk_id": chunk[1]}]}
            return json.dumps({"claims": [claim], "insufficient": False})
        return json.dumps({"insufficient": True})


class SyntheticRetriever:
    """Chunks from the documents in scope, as the vector store would return them."""

    def __init__(self) -> None:
        self._latency = _delay("LOAD_SEARCH_LATENCY_MS")

    def search(self, query: str, scope: RetrievalScope, *, top_k: int) -> list[RetrievedChunk]:
        if self._latency:
            time.sleep(self._latency)
        documents = sorted(scope.document_ids)[:top_k]
        return [
            RetrievedChunk(
                point_id=str(uuid.uuid5(doc, "chunk-0")),
                org_id=scope.org_id,
                document_id=doc,
                document_version_id=uuid.uuid5(doc, "version-1"),
                chunk_index=0,
                page=1,
                section="1. Policy",
                text="Employees may claim travel meals up to the daily limit with a receipt.",
                score=0.9 - 0.01 * rank,
            )
            for rank, doc in enumerate(documents)
        ]


def create_load_app() -> FastAPI:
    settings = get_settings()
    app = create_app(settings)
    model = ScriptedModel()
    answers = AnswerService(retriever=SyntheticRetriever(), llm=model, top_k=5)
    deps = build_agent_deps(
        settings,
        llm=model,
        answer_service=answers,
        session_factory=app.state.session_factory,
        erp=EvaluationErp(),
    )
    graph = build_agent_graph(deps, checkpointer=InMemorySaver())
    app.state.answer_service = answers
    app.state.agent_runs = AgentRunService(graph, app.state.session_factory)
    return app
