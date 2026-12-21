"""P6-05: the reimbursement endpoints: who sees a request, and the manual resume."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date

import pytest
from apps.mock_erp.app import ErpSettings
from apps.mock_erp.app import create_app as create_erp
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.agents.fakes import make_deps
from tests.conftest import Api, Tenant
from tests.unit.ingestion.builders import make_pdf
from tests.workflows.conftest import EXPENSE
from tests.workflows.test_reimbursement_agent import Model

from nexusai.agents.graph import build_agent_graph
from nexusai.api.app import create_app
from nexusai.core.config import Settings
from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.reimbursement import ReimbursementStatus as S
from nexusai.db.models.user import User
from nexusai.db.repositories.reimbursement import ReimbursementRepository
from nexusai.integrations.erp import HttpErpClient
from nexusai.llm.fake import FakeLLM
from nexusai.services.agent_runs import AgentRunService
from nexusai.workflows.extraction import ExpenseExtractor
from nexusai.workflows.intake import ReimbursementDeps
from nexusai.workflows.reimbursement import open_draft, transition

FAILED_PATH = [S.VALIDATED, S.PENDING_APPROVAL, S.APPROVED, S.FAILED]


@dataclass
class Setup:
    http: AsyncClient
    app: FastAPI
    erp: FastAPI
    people: dict[str, Tenant]
    other_org_admin: Tenant


@pytest.fixture
async def setup(settings: Settings, engine: AsyncEngine) -> AsyncIterator[Setup]:
    app = create_app(settings, engine=engine, readiness_checks={})
    erp = create_erp(ErpSettings(api_keys="k"))
    app.state.erp_client = HttpErpClient("http://erp", "k", transport=ASGITransport(app=erp))
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        api = Api(http)
        admin = await api.register("Acme", "admin@acme.example.com")
        people = {"org_admin": admin}
        for name, role in [
            ("employee", "employee"),
            ("peer", "employee"),
            ("manager", "manager"),
            ("other_manager", "manager"),
        ]:
            people[name] = await api.add_user(admin, f"{name}@acme.example.com", [role])
        factory: async_sessionmaker[AsyncSession] = app.state.session_factory
        async with factory() as s:
            finance = Department(org_id=admin.org_id, name="Finance")
            hr = Department(org_id=admin.org_id, name="HR")
            s.add_all([finance, hr])
            await s.flush()
            for name in ("employee", "peer", "manager"):
                user = await s.get(User, people[name].user_id)
                assert user is not None
                user.department_id = finance.id
            other = await s.get(User, people["other_manager"].user_id)
            assert other is not None
            other.department_id = hr.id
            await s.commit()
        other_org = await api.register("Globex", "admin@globex.example.com")
        yield Setup(http, app, erp, people, other_org)


async def request_in(setup: Setup, path: list[S]) -> uuid.UUID:
    factory: async_sessionmaker[AsyncSession] = setup.app.state.session_factory
    employee = setup.people["employee"]
    async with factory() as s:
        repo = ReimbursementRepository(s, employee.org_id)
        user = await s.get(User, employee.user_id)
        assert user is not None
        request = await open_draft(
            repo, user_id=employee.user_id, department_id=user.department_id, fields=EXPENSE
        )
        for target in path:
            await transition(repo, request, target, actor_user_id=None, reason="test")
        await s.commit()
        return request.id


def headers(setup: Setup, who: str) -> dict[str, str]:
    if who == "other_org_admin":
        return setup.other_org_admin.headers
    return setup.people[who].headers


async def test_the_list_shows_only_your_own_requests(setup: Setup) -> None:
    request_id = await request_in(setup, [])

    mine = await setup.http.get("/api/v1/reimbursements", headers=headers(setup, "employee"))
    theirs = await setup.http.get("/api/v1/reimbursements", headers=headers(setup, "peer"))

    assert [r["id"] for r in mine.json()["items"]] == [str(request_id)]
    assert theirs.json()["items"] == []


@pytest.mark.parametrize(
    ("who", "status"),
    [
        ("employee", 200),
        ("manager", 200),  # approver in the same department
        ("org_admin", 200),
        ("peer", 404),
        ("other_manager", 404),  # approver, other department
        ("other_org_admin", 404),
    ],
)
async def test_a_request_is_visible_to_its_requester_and_approvers_only(
    setup: Setup, who: str, status: int
) -> None:
    request_id = await request_in(setup, [])

    resp = await setup.http.get(f"/api/v1/reimbursements/{request_id}", headers=headers(setup, who))

    assert resp.status_code == status


async def test_resuming_a_failed_request_submits_it_once(setup: Setup) -> None:
    request_id = await request_in(setup, FAILED_PATH)
    url = f"/api/v1/reimbursements/{request_id}/resume"

    first = await setup.http.post(url, headers=headers(setup, "employee"))
    again = await setup.http.post(url, headers=headers(setup, "employee"))

    assert first.status_code == 200, first.text
    assert first.json()["outcome"] == "completed"
    assert first.json()["request"]["status"] == "completed"
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "illegal_transition"
    records = [r for c in setup.erp.state.store.clients.values() for r in c.records.values()]
    assert [r.id for r in records] == [first.json()["request"]["erp_id"]]


async def test_only_a_failed_request_can_be_resumed(setup: Setup) -> None:
    request_id = await request_in(setup, [S.VALIDATED, S.PENDING_APPROVAL])

    resp = await setup.http.post(
        f"/api/v1/reimbursements/{request_id}/resume", headers=headers(setup, "manager")
    )

    assert resp.status_code == 409


async def test_someone_who_cannot_see_a_request_cannot_resume_it(setup: Setup) -> None:
    request_id = await request_in(setup, FAILED_PATH)

    resp = await setup.http.post(
        f"/api/v1/reimbursements/{request_id}/resume", headers=headers(setup, "peer")
    )

    assert resp.status_code == 404
    assert setup.erp.state.store.clients == {}


# --- POST /agent/runs/with-receipt ---------------------------------------------------------


def _agent(setup: Setup) -> None:
    """A real agent graph with the scripted model from the workflow tests."""

    model = Model()
    factory = setup.app.state.session_factory
    deps = make_deps(
        factory,
        model,
        reimbursements=ReimbursementDeps(
            extractor_for=lambda cats: ExpenseExtractor(FakeLLM(model), categories=cats),
            erp=setup.app.state.erp_client,
            today=lambda: date(2026, 11, 10),
        ),
    )
    graph = build_agent_graph(deps, checkpointer=InMemorySaver())
    setup.app.state.agent_runs = AgentRunService(graph, factory)


async def _acme_policy(setup: Setup) -> None:

    factory = setup.app.state.session_factory
    async with factory() as s:
        await s.execute(
            update(Organization)
            .where(Organization.id == setup.people["employee"].org_id)
            .values(slug="acmebank")
        )
        await s.commit()


async def test_a_receipt_sent_with_the_message_reaches_the_claim(setup: Setup) -> None:

    await _acme_policy(setup)
    _agent(setup)
    pdf = make_pdf(["Hilton Cairo\nDate: 2026-11-03\nTotal: 180.00 USD"])

    resp = await setup.http.post(
        "/api/v1/agent/runs/with-receipt",
        headers=headers(setup, "employee"),
        data={"message": "Please file my hotel: 1 night at 180 USD on 2026-11-03."},
        files={"file": ("receipt.pdf", pdf, "application/pdf")},
    )

    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "awaiting_approval"
    listed = await setup.http.get("/api/v1/reimbursements", headers=headers(setup, "employee"))
    (claim,) = listed.json()["items"]
    assert claim["receipt"]["merchant"] == "Hilton Cairo"


async def test_an_unreadable_receipt_is_refused_before_the_agent_runs(setup: Setup) -> None:
    _agent(setup)

    resp = await setup.http.post(
        "/api/v1/agent/runs/with-receipt",
        headers=headers(setup, "employee"),
        data={"message": "file this"},
        files={"file": ("receipt.pdf", b"%PDF-1.4 broken", "application/pdf")},
    )

    assert 400 <= resp.status_code < 500
    runs = await setup.http.get("/api/v1/reimbursements", headers=headers(setup, "employee"))
    assert runs.json()["items"] == []


async def test_a_receipt_over_the_upload_limit_is_413(setup: Setup) -> None:
    _agent(setup)
    setup.app.state.settings = setup.app.state.settings.model_copy(update={"max_upload_bytes": 100})

    resp = await setup.http.post(
        "/api/v1/agent/runs/with-receipt",
        headers=headers(setup, "employee"),
        data={"message": "file this"},
        files={"file": ("receipt.pdf", b"%PDF-" + b"x" * 500, "application/pdf")},
    )

    assert resp.status_code == 413


async def test_departments_lists_only_your_own_organization(setup: Setup) -> None:
    mine = await setup.http.get("/api/v1/departments", headers=headers(setup, "employee"))
    theirs = await setup.http.get("/api/v1/departments", headers=headers(setup, "other_org_admin"))

    assert [d["name"] for d in mine.json()] == ["Finance", "HR"]
    assert theirs.json() == []
