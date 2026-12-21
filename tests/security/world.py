"""One realistic two-tenant world for the P5-08 security suites.

Organization A ("Acme") has every role, a document with a retrievable chunk, an answered
conversation, and an agent run paused on a pending approval. Organization B ("Globex") has an
org admin (who holds every permission in B) and an employee. The model and retriever are the
deterministic fakes; tokens, users and rows are real.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nexusai.agents.graph import build_agent_graph
from nexusai.api.app import create_app
from nexusai.core.config import Settings
from nexusai.core.constants import AccessLevel
from nexusai.db.models.organization import Department
from nexusai.db.models.user import User
from nexusai.db.repositories.reimbursement import ReimbursementRepository
from nexusai.llm.fake import FakeLLM
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.answers import AnswerService
from nexusai.workflows.reimbursement import open_draft
from tests.agents.fakes import make_deps
from tests.api.test_agent import scripted_model
from tests.conftest import Api, Tenant
from tests.integration.test_access_resolution import make_doc
from tests.integration.test_answer_service import FakeStore
from tests.workflows.conftest import EXPENSE

ROLES = ("employee", "manager", "dept_admin", "org_admin", "auditor")
CHUNK_TEXT = "Acme hotel limit: 5000 EGP per night."


@dataclass
class World:
    acme: dict[str, Tenant]  # role -> user of org A
    globex: dict[str, Tenant]  # "org_admin" and "employee" of org B
    document_id: uuid.UUID
    chunk_id: str
    conversation_id: str
    run_id: str
    approval_id: str
    request_id: str
    llm: FakeLLM

    def ids(self) -> dict[str, str]:
        return {
            "document_id": str(self.document_id),
            "conversation_id": self.conversation_id,
            "run_id": self.run_id,
            "approval_id": self.approval_id,
            "request_id": self.request_id,
            # No dead letters exist: a permitted caller gets 404, which is all the matrix needs.
            "task_id": "00000000-0000-0000-0000-000000000000",
        }


@pytest.fixture
def store() -> FakeStore:
    return FakeStore()


@pytest.fixture
def llm(store: FakeStore) -> FakeLLM:
    """Answers with every chunk it is shown, so a leak would surface as a citation."""

    def answer(system: str, user: str) -> str:
        cited = [r.point_id for r in store.rows if r.point_id in user]
        if not cited:
            return json.dumps({"claims": [], "insufficient": True})
        claim = {"text": "Per policy.", "citations": [{"chunk_id": c} for c in cited]}
        return json.dumps({"claims": [claim], "insufficient": False})

    return FakeLLM(answer)


@pytest.fixture
def app(settings: Settings, engine: AsyncEngine, store: FakeStore, llm: FakeLLM) -> FastAPI:
    app = create_app(settings, engine=engine, readiness_checks={})
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    graph = build_agent_graph(make_deps(factory, scripted_model), checkpointer=InMemorySaver())
    app.state.agent_runs = AgentRunService(graph, factory)
    app.state.answer_service = AnswerService(retriever=store, llm=llm)
    return app


@pytest.fixture
async def http(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def world(http: AsyncClient, session: AsyncSession, store: FakeStore, llm: FakeLLM) -> World:
    api = Api(http)
    admin = await api.register("Acme", "org_admin@acme.example.com")
    acme = {"org_admin": admin}
    for role in ROLES[:3] + ROLES[4:]:
        acme[role] = await api.add_user(admin, f"{role}@acme.example.com", [role])
    finance = Department(org_id=admin.org_id, name="Finance")
    session.add(finance)
    await session.flush()
    for role in ("employee", "manager", "dept_admin"):
        user = await session.get(User, acme[role].user_id)
        assert user is not None
        user.department_id = finance.id
    doc = await make_doc(
        session,
        SimpleNamespace(id=admin.org_id),
        finance,
        "ACME-TRAVEL",
        access=AccessLevel.ALL_EMPLOYEES,
    )
    await session.commit()
    chunk_id = store.add(admin.org_id, doc.id, CHUNK_TEXT)

    g_admin = await api.register("Globex", "org_admin@globex.example.com")
    globex = {
        "org_admin": g_admin,
        "employee": await api.add_user(g_admin, "employee@globex.example.com", ["employee"]),
    }

    employee = acme["employee"].headers
    answered = await http.post(
        "/api/v1/answers", headers=employee, json={"question": "What is the hotel limit?"}
    )
    assert answered.json()["status"] == "answered", answered.text
    run = await http.post(
        "/api/v1/agent/runs", headers=employee, json={"message": "submit my hotel expense"}
    )
    assert run.json()["status"] == "awaiting_approval", run.text
    # A reimbursement as the agent's reimbursement path would leave it (that path has its own
    # tests in tests/workflows/); this world's agent runs the generic step machinery.
    reimbursement = await open_draft(
        ReimbursementRepository(session, admin.org_id),
        user_id=acme["employee"].user_id,
        department_id=finance.id,
        fields=EXPENSE,
    )
    await session.commit()
    return World(
        acme=acme,
        globex=globex,
        document_id=doc.id,
        chunk_id=chunk_id,
        conversation_id=answered.json()["conversation_id"],
        run_id=run.json()["id"],
        approval_id=run.json()["approvals"][0]["id"],
        request_id=str(reimbursement.id),
        llm=llm,
    )
