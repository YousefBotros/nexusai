import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.agents.fakes import make_deps
from tests.agents.test_agent_runs import SUBMIT_PLAN
from tests.conftest import Api, Tenant

from nexusai.agents.graph import CHIT_CHAT_REPLY, build_agent_graph
from nexusai.api.app import create_app
from nexusai.core.config import Settings
from nexusai.db.models.organization import Department
from nexusai.db.models.user import User
from nexusai.services.agent_runs import AgentRunService


def scripted_model(system: str, user: str) -> str:
    """Answers by prompt and message, so request order never matters."""
    if "You classify one message" in system:
        intent = "workflow_request" if "submit" in user else "chit_chat"
        return json.dumps({"intent": intent, "confidence": 0.9})
    return SUBMIT_PLAN


@pytest.fixture
def app(settings: Settings, engine: AsyncEngine) -> FastAPI:
    app = create_app(settings, engine=engine, readiness_checks={})
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    graph = build_agent_graph(make_deps(factory, scripted_model), checkpointer=InMemorySaver())
    app.state.agent_runs = AgentRunService(graph, factory)
    return app


@pytest.fixture
async def http(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


class People:
    admin: Tenant
    requester: Tenant
    manager: Tenant
    peer: Tenant
    foreign_admin: Tenant


@pytest.fixture
async def people(http: AsyncClient, session: AsyncSession) -> People:
    api = Api(http)
    p = People()
    p.admin = await api.register("Acmebank", "admin@acme.example.com")
    p.requester = await api.add_user(p.admin, "req@acme.example.com", ["employee"])
    p.manager = await api.add_user(p.admin, "mgr@acme.example.com", ["manager"])
    p.peer = await api.add_user(p.admin, "peer@acme.example.com", ["employee"])
    p.foreign_admin = await api.register("Telcoco", "admin@telco.example.com")
    finance = Department(org_id=p.admin.org_id, name="Finance")
    session.add(finance)
    await session.flush()
    for t in (p.requester, p.manager, p.peer):
        user = await session.get(User, t.user_id)
        assert user is not None
        user.department_id = finance.id
    await session.commit()
    return p


async def start(http: AsyncClient, who: Tenant, message: str) -> dict[str, Any]:
    resp = await http.post("/api/v1/agent/runs", headers=who.headers, json={"message": message})
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def test_a_run_answers_and_is_readable_by_its_owner(
    http: AsyncClient, people: People
) -> None:
    run = await start(http, people.requester, "hello")

    assert (run["status"], run["reply"], run["approvals"]) == ("completed", CHIT_CHAT_REPLY, [])
    got = await http.get(f"/api/v1/agent/runs/{run['id']}", headers=people.requester.headers)
    assert got.status_code == 200
    assert got.json()["id"] == run["id"]


@pytest.mark.parametrize("who", ["peer", "manager", "admin", "foreign_admin"])
async def test_a_run_without_approvals_is_missing_for_everyone_else(
    http: AsyncClient, people: People, who: str
) -> None:
    run = await start(http, people.requester, "hello")

    resp = await http.get(f"/api/v1/agent/runs/{run['id']}", headers=getattr(people, who).headers)

    assert resp.status_code == 404


async def test_a_run_request_cannot_carry_identity(http: AsyncClient, people: People) -> None:
    resp = await http.post(
        "/api/v1/agent/runs",
        headers=people.requester.headers,
        json={"message": "hello", "user_id": str(people.manager.user_id)},
    )

    assert resp.status_code == 422


async def test_starting_a_run_needs_a_token(http: AsyncClient) -> None:
    resp = await http.post("/api/v1/agent/runs", json={"message": "hello"})

    assert resp.status_code == 401


async def test_a_paused_run_shows_its_pending_approval_to_the_right_approvers_only(
    http: AsyncClient, people: People
) -> None:
    run = await start(http, people.requester, "submit my hotel expense")

    assert run["status"] == "awaiting_approval"
    (pending,) = run["approvals"]
    assert (pending["status"], pending["tool"]) == ("pending", "create_reimbursement_request")
    for who, expected in [
        ("manager", [pending["id"]]),
        ("admin", [pending["id"]]),
        ("foreign_admin", []),
    ]:
        resp = await http.get("/api/v1/approvals", headers=getattr(people, who).headers)
        assert [a["id"] for a in resp.json()] == expected, who
    for who in ("requester", "peer"):  # no workflow:approve at all
        resp = await http.get("/api/v1/approvals", headers=getattr(people, who).headers)
        assert resp.status_code == 403, who


async def test_an_approver_decides_once_and_the_run_completes(
    http: AsyncClient, people: People
) -> None:
    run = await start(http, people.requester, "submit my hotel expense")
    approval_id = run["approvals"][0]["id"]
    url = f"/api/v1/approvals/{approval_id}/decision"

    resp = await http.post(url, headers=people.manager.headers, json={"decision": "approve"})

    assert resp.status_code == 200
    assert resp.json()["status"] == "completed"
    assert resp.json()["approvals"][0]["status"] == "approved"
    again = await http.post(url, headers=people.manager.headers, json={"decision": "reject"})
    assert again.status_code == 409
    seen = await http.get(f"/api/v1/agent/runs/{run['id']}", headers=people.manager.headers)
    assert seen.status_code == 200


async def test_an_approval_request_and_its_decision_are_audited(
    http: AsyncClient, people: People
) -> None:
    run = await start(http, people.requester, "submit my hotel expense")
    approval_id = run["approvals"][0]["id"]
    await http.post(
        f"/api/v1/approvals/{approval_id}/decision",
        headers=people.manager.headers,
        json={"decision": "reject", "reason": "no receipt"},
    )

    resp = await http.get(
        "/api/v1/audit-logs",
        headers=people.admin.headers,
        params={"action": "approval.", "resource_id": approval_id},
    )

    decided, requested = resp.json()["items"]
    assert (requested["action"], requested["actor_user_id"]) == (
        "approval.requested",
        str(people.requester.user_id),
    )
    assert (decided["action"], decided["actor_user_id"]) == (
        "approval.decided",
        str(people.manager.user_id),
    )
    assert decided["detail"]["status"] == "rejected"
    assert "no receipt" not in str(resp.json())  # the reason stays on the approval itself


@pytest.mark.parametrize(
    ("who", "status"), [("requester", 403), ("peer", 403), ("foreign_admin", 404)]
)
async def test_a_decision_by_anyone_else_is_refused(
    http: AsyncClient, people: People, who: str, status: int
) -> None:
    """Without workflow:approve it is a 403 before any lookup; with it but out of scope, a 404."""
    run = await start(http, people.requester, "submit my hotel expense")
    url = f"/api/v1/approvals/{run['approvals'][0]['id']}/decision"

    resp = await http.post(url, headers=getattr(people, who).headers, json={"decision": "approve"})

    assert resp.status_code == status


async def test_an_unknown_approval_is_a_404(http: AsyncClient, people: People) -> None:
    resp = await http.post(
        f"/api/v1/approvals/{uuid.uuid4()}/decision",
        headers=people.manager.headers,
        json={"decision": "approve"},
    )

    assert resp.status_code == 404


def parse_sse(text: str) -> list[tuple[str, dict[str, Any]]]:
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


async def test_events_stream_every_step_in_order_then_the_run(
    http: AsyncClient, people: People
) -> None:
    run = await start(http, people.requester, "hello")

    resp = await http.get(
        f"/api/v1/agent/runs/{run['id']}/events", headers=people.requester.headers
    )

    assert resp.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(resp.text)
    assert [(e, d.get("node")) for e, d in events] == [
        ("step", "guard_input"),
        ("step", "contextualize"),
        ("step", "classify_intent"),
        ("step", "chit_chat"),
        ("step", "validate_output"),
        ("run", None),
    ]
    assert events[-1][1]["status"] == "completed"


async def test_events_of_someone_elses_run_are_a_404(http: AsyncClient, people: People) -> None:
    run = await start(http, people.requester, "hello")

    resp = await http.get(f"/api/v1/agent/runs/{run['id']}/events", headers=people.peer.headers)

    assert resp.status_code == 404


async def test_without_a_configured_model_the_agent_is_unavailable(
    settings: Settings, engine: AsyncEngine
) -> None:
    app = create_app(settings, engine=engine, readiness_checks={})
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        admin = await Api(c).register("Acmebank", "admin@acme.example.com")
        resp = await c.post("/api/v1/agent/runs", headers=admin.headers, json={"message": "hi"})

    assert resp.status_code == 503


async def test_a_follow_up_run_continues_the_conversation_it_names(
    http: AsyncClient, people: People
) -> None:
    first = await start(http, people.requester, "hello")

    resp = await http.post(
        "/api/v1/agent/runs",
        headers=people.requester.headers,
        json={"message": "hello again", "conversation_id": first["conversation_id"]},
    )

    assert resp.status_code == 201
    assert resp.json()["conversation_id"] == first["conversation_id"]


async def test_continuing_someone_elses_conversation_is_a_404(
    http: AsyncClient, people: People
) -> None:
    theirs = await start(http, people.peer, "hello")

    resp = await http.post(
        "/api/v1/agent/runs",
        headers=people.requester.headers,
        json={"message": "hi", "conversation_id": theirs["conversation_id"]},
    )

    assert resp.status_code == 404


async def test_only_a_redacted_copy_of_the_message_is_stored(
    http: AsyncClient, people: People
) -> None:
    run = await start(http, people.requester, "hello, my card is 4111 1111 1111 1111")

    stored = await http.get(f"/api/v1/agent/runs/{run['id']}", headers=people.requester.headers)

    assert stored.json()["message"] == "hello, my card is [REDACTED:card_number]"
