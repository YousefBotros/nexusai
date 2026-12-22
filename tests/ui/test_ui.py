"""P6-06: the web UI, driven through its real HTTP stack against the real API app and test
database. The model, retriever and ERP are the fakes the API tests use."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from apps.ui.app import create_app as create_ui
from apps.ui.sessions import COOKIE_NAME
from apps.ui.settings import UiSettings
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select

from nexusai.core.constants import AccessLevel
from nexusai.db.models.organization import Department
from nexusai.llm.base import LLMUnavailable
from nexusai.llm.fake import FakeLLM
from nexusai.services.answers import AnswerService
from tests.api.test_reimbursements import (
    FAILED_PATH,
    Setup,
    _acme_policy,
    _agent,
    request_in,
    setup,  # noqa: F401  (fixture)
)
from tests.conftest import PASSWORD
from tests.integration.test_access_resolution import make_doc
from tests.integration.test_answer_service import FakeStore, answer_json
from tests.unit.ingestion.builders import make_pdf

CSRF = re.compile(r'name="csrf_token" value="([^"]+)"')


@dataclass
class Ui:
    app: FastAPI
    http: AsyncClient
    api: Setup

    @property
    def csrf(self) -> str:
        session = self.app.state.sessions.get(self.http.cookies.get(COOKIE_NAME))
        assert session is not None
        return str(session.csrf)

    async def sign_in(self, who: str) -> Response:
        page = await self.http.get("/login")
        token = CSRF.search(page.text)
        assert token is not None
        return await self.http.post(
            "/login",
            data={
                "email": "admin@acme.example.com"
                if who == "org_admin"
                else f"{who}@acme.example.com",
                "password": PASSWORD,
                "csrf_token": token.group(1),
            },
        )

    async def post(self, url: str, **data: str) -> Response:
        return await self.http.post(url, data={**data, "csrf_token": self.csrf})


@pytest.fixture
async def ui(setup: Setup) -> AsyncIterator[Ui]:  # noqa: F811
    transport = ASGITransport(app=setup.app, raise_app_exceptions=False)
    app = create_ui(UiSettings(api_base_url="http://api"), api_transport=transport)
    ui_transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=ui_transport, base_url="http://ui") as http:
        yield Ui(app, http, setup)


async def _answer_with_source(api: Setup, answer: str) -> None:
    factory = api.app.state.session_factory
    org_id = api.people["employee"].org_id
    async with factory() as s:
        dept = (
            await s.scalars(
                select(Department).where(Department.org_id == org_id, Department.name == "Finance")
            )
        ).one()
        doc = await make_doc(
            s, SimpleNamespace(id=org_id), dept, "TRAVEL-POL-7", access=AccessLevel.ALL_EMPLOYEES
        )
        await s.commit()
    store = FakeStore()
    chunk = store.add(org_id, doc.id, answer, page=3)
    llm = FakeLLM([answer_json((answer, [chunk]))])
    api.app.state.answer_service = AnswerService(retriever=store, llm=llm)


# --- sessions, cookies, CSRF ---------------------------------------------------------------


async def test_the_liveness_probe_answers_without_a_session(ui: Ui) -> None:
    resp = await ui.http.get("/health/live")

    assert resp.status_code == 200 and resp.json() == {"status": "ok"}
    assert "set-cookie" not in resp.headers


async def test_the_session_cookie_is_httponly_and_samesite_strict(ui: Ui) -> None:
    resp = await ui.http.get("/login")

    cookie = resp.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=strict" in cookie


async def test_pages_carry_a_strict_content_security_policy(ui: Ui) -> None:
    resp = await ui.http.get("/login")

    csp = resp.headers["content-security-policy"]
    assert "script-src 'self';" in csp
    assert "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp


async def test_signing_in_without_the_csrf_token_is_refused(ui: Ui) -> None:
    await ui.http.get("/login")

    resp = await ui.http.post(
        "/login", data={"email": "employee@acme.example.com", "password": PASSWORD}
    )

    assert resp.status_code == 403


async def test_signing_in_replaces_the_anonymous_session(ui: Ui) -> None:
    await ui.http.get("/login")
    before = ui.http.cookies.get(COOKIE_NAME)

    resp = await ui.sign_in("employee")

    assert resp.status_code == 303
    assert resp.headers["location"] == "/chat"
    assert ui.http.cookies.get(COOKIE_NAME) != before
    assert ui.app.state.sessions.get(before) is None


async def test_a_wrong_password_shows_one_message_for_every_cause(ui: Ui) -> None:
    page = await ui.http.get("/login")
    token = CSRF.search(page.text)
    assert token is not None

    resp = await ui.http.post(
        "/login",
        data={
            "email": "employee@acme.example.com",
            "password": "wrong-password",
            "csrf_token": token.group(1),
        },
    )

    assert resp.status_code == 200
    assert "Email or password is incorrect." in resp.text


async def test_the_browser_never_receives_an_api_token(ui: Ui) -> None:
    resp = await ui.sign_in("employee")
    chat = await ui.http.get("/chat")

    session = ui.app.state.sessions.get(ui.http.cookies.get(COOKIE_NAME))
    assert session.access_token not in resp.text + chat.text + str(resp.headers)
    assert list(ui.http.cookies.keys()) == [COOKIE_NAME]


async def test_pages_need_a_signed_in_session(ui: Ui) -> None:
    resp = await ui.http.get("/expenses")

    assert resp.status_code == 303
    assert resp.headers["location"] == "/login"


async def test_htmx_requests_without_a_session_are_sent_to_sign_in(ui: Ui) -> None:
    resp = await ui.http.get("/chat/stream/x", headers={"HX-Request": "true"})

    assert resp.headers["hx-redirect"] == "/login"


async def test_a_state_change_without_the_csrf_token_is_refused(ui: Ui) -> None:
    await ui.sign_in("employee")

    resp = await ui.http.post("/chat/ask", data={"question": "What is the hotel limit?"})

    assert resp.status_code == 403


async def test_the_csrf_header_is_accepted_in_place_of_the_form_field(ui: Ui) -> None:
    await ui.sign_in("employee")

    resp = await ui.http.post(
        "/chat/ask", data={"question": "Hotel limit?"}, headers={"X-CSRF-Token": ui.csrf}
    )

    assert resp.status_code == 200


async def test_an_expired_access_token_is_refreshed_without_signing_out(ui: Ui) -> None:
    await ui.sign_in("employee")
    session = ui.app.state.sessions.get(ui.http.cookies.get(COOKIE_NAME))
    session.access_token = "expired"

    resp = await ui.http.get("/expenses")

    assert resp.status_code == 200
    assert session.access_token != "expired"


async def test_when_the_refresh_fails_the_user_signs_in_again(ui: Ui) -> None:
    await ui.sign_in("employee")
    session = ui.app.state.sessions.get(ui.http.cookies.get(COOKIE_NAME))
    session.access_token = "expired"
    session.refresh_token = "revoked"

    resp = await ui.http.get("/expenses")

    assert resp.headers["location"] == "/login"
    assert ui.app.state.sessions.get(session.id) is None


async def test_signing_out_ends_the_session(ui: Ui) -> None:
    await ui.sign_in("employee")
    old = ui.http.cookies.get(COOKIE_NAME)

    resp = await ui.post("/logout")

    assert resp.headers["location"] == "/login"
    assert ui.app.state.sessions.get(old) is None


def test_production_refuses_insecure_cookies() -> None:
    with pytest.raises(ValueError, match="UI_COOKIE_SECURE"):
        UiSettings(env="prod", cookie_secure=False)


# --- chat --------------------------------------------------------------------------------


async def test_a_question_streams_its_stages_and_then_the_cited_answer(ui: Ui) -> None:
    await _answer_with_source(ui.api, "The hotel limit is 5000 EGP per night.")
    await ui.sign_in("employee")

    asked = await ui.post("/chat/ask", question="What is the hotel limit?")
    ticket = re.search(r'sse-connect="/chat/stream/([^"]+)"', asked.text)
    assert ticket is not None
    stream = await ui.http.get(f"/chat/stream/{ticket.group(1)}")

    assert "event: stage" in stream.text
    assert "Checking every citation" in stream.text
    assert "The hotel limit is 5000 EGP per night." in stream.text
    assert "p. 3" in stream.text
    assert stream.text.rstrip().endswith("event: done\ndata:")


async def test_an_unanswerable_question_tells_the_user_who_to_ask(ui: Ui) -> None:
    ui.api.app.state.answer_service = AnswerService(retriever=FakeStore(), llm=FakeLLM([]))
    await ui.sign_in("employee")

    asked = await ui.post("/chat/ask", question="How many weeks of sabbatical do I get?")
    ticket = re.search(r'sse-connect="/chat/stream/([^"]+)"', asked.text)
    assert ticket is not None
    stream = await ui.http.get(f"/chat/stream/{ticket.group(1)}")

    assert "check with your manager, HR, or the team responsible" in stream.text


async def test_with_the_model_down_the_passages_are_shown_with_a_notice(ui: Ui) -> None:
    await _answer_with_source(ui.api, "The hotel limit is 5000 EGP per night.")
    service = ui.api.app.state.answer_service
    ui.api.app.state.answer_service = AnswerService(
        retriever=service._retriever, llm=FakeLLM([LLMUnavailable("down")])
    )
    await ui.sign_in("employee")

    asked = await ui.post("/chat/ask", question="What is the hotel limit?")
    ticket = re.search(r'sse-connect="/chat/stream/([^"]+)"', asked.text)
    assert ticket is not None
    stream = await ui.http.get(f"/chat/stream/{ticket.group(1)}")

    assert "temporarily unavailable" in stream.text
    assert "<blockquote>The hotel limit is 5000 EGP per night.</blockquote>" in stream.text
    assert "TRAVEL-POL-7, p. 3" in stream.text


async def test_question_text_is_escaped(ui: Ui) -> None:
    await ui.sign_in("employee")

    asked = await ui.post("/chat/ask", question="<script>alert(1)</script>")

    assert "<script>alert" not in asked.text
    assert "&lt;script&gt;" in asked.text


async def test_a_stream_ticket_works_once_and_only_for_its_session(ui: Ui) -> None:
    await _answer_with_source(ui.api, "The hotel limit is 5000 EGP per night.")
    await ui.sign_in("employee")
    asked = await ui.post("/chat/ask", question="What is the hotel limit?")
    ticket = re.search(r'sse-connect="/chat/stream/([^"]+)"', asked.text)
    assert ticket is not None

    await ui.http.get(f"/chat/stream/{ticket.group(1)}")
    again = await ui.http.get(f"/chat/stream/{ticket.group(1)}")

    assert "This question expired." in again.text


# --- expenses, runs and approvals ----------------------------------------------------------


async def test_an_expense_with_a_receipt_goes_to_the_managers_inbox(ui: Ui) -> None:
    await _acme_policy(ui.api)
    _agent(ui.api)
    await ui.sign_in("employee")
    pdf = make_pdf(["Hilton Cairo\nDate: 2026-11-03\nTotal: 180.00 USD"])

    filed = await ui.http.post(
        "/expenses",
        data={
            "message": "Please file my hotel: 1 night at 180 USD on 2026-11-03.",
            "csrf_token": ui.csrf,
        },
        files={"receipt": ("receipt.pdf", pdf, "application/pdf")},
    )
    run_url = filed.headers["location"]
    run_page = await ui.http.get(run_url)
    events = await ui.http.get(f"{run_url}/stream")

    assert run_url.startswith("/runs/")
    assert 'sse-connect="' in run_page.text
    assert "awaiting approval" in events.text
    ui.http.cookies.clear()
    await ui.sign_in("manager")
    inbox = await ui.http.get("/approvals")
    assert "Hotel (domestic) · 180.00 USD" in inbox.text


async def test_a_manager_approves_and_the_claim_reaches_the_erp(ui: Ui) -> None:
    await _acme_policy(ui.api)
    _agent(ui.api)
    run = await ui.api.http.post(
        "/api/v1/agent/runs/with-receipt",
        headers=ui.api.people["employee"].headers,
        data={"message": "Please file my hotel: 1 night at 180 USD on 2026-11-03."},
        files={"file": ("r.pdf", make_pdf(["Hilton Cairo\nTotal: 180.00 USD"]), "application/pdf")},
    )
    approval_id = run.json()["approvals"][0]["id"]
    await ui.sign_in("manager")

    decided = await ui.post(f"/approvals/{approval_id}/decide", decision="approve")

    assert "completed" in decided.text
    assert "ERP" in decided.text


async def test_an_employee_has_no_approvals_page(ui: Ui) -> None:
    await ui.sign_in("employee")

    chat = await ui.http.get("/chat")
    inbox = await ui.http.get("/approvals")

    assert 'href="/approvals"' not in chat.text
    assert "Your role doesn't include approvals." in inbox.text


async def test_a_failed_submission_can_be_retried_from_the_expenses_page(ui: Ui) -> None:
    request_id = await request_in(ui.api, FAILED_PATH)
    await ui.sign_in("employee")

    page = await ui.http.get("/expenses")
    retried = await ui.post(f"/expenses/{request_id}/resume")
    after = await ui.http.get(retried.headers["location"])

    assert f'action="/expenses/{request_id}/resume"' in page.text
    assert "Submitted. ERP reference" in after.text
    assert "completed" in after.text


async def test_someone_elses_run_is_not_found(ui: Ui) -> None:
    await _acme_policy(ui.api)
    _agent(ui.api)
    run = await ui.api.http.post(
        "/api/v1/agent/runs",
        headers=ui.api.people["employee"].headers,
        json={"message": "Please file my hotel: 1 night at 180 USD on 2026-11-03."},
    )
    await ui.sign_in("peer")

    resp = await ui.http.get(f"/runs/{run.json()['id']}")

    assert "doesn't exist, or it isn't yours to see" in resp.text


# --- documents ---------------------------------------------------------------------------


async def test_an_org_admin_uploads_a_document_from_the_documents_page(ui: Ui) -> None:
    await ui.sign_in("org_admin")
    page = await ui.http.get("/documents")
    department = re.search(r'<option value="([0-9a-f-]{36})"', page.text)
    assert department is not None

    uploaded = await ui.http.post(
        "/documents",
        data={
            "department_id": department.group(1),
            "classification": "INTERNAL",
            "document_type": "policy",
            "title": "Travel policy",
            "csrf_token": ui.csrf,
        },
        files={"file": ("travel.txt", b"Hotels are capped at 200 USD a night.", "text/plain")},
    )
    after = await ui.http.get(uploaded.headers["location"])

    assert "Uploaded \u201cTravel policy\u201d" in after.text
    assert "<td>Travel policy" in after.text


async def test_a_file_over_the_upload_limit_is_refused_by_the_ui(ui: Ui) -> None:
    ui.app.state.ui_settings.max_upload_bytes = 10
    await ui.sign_in("employee")

    filed = await ui.http.post(
        "/expenses",
        data={"message": "Hotel, 180 USD on 2026-11-03", "csrf_token": ui.csrf},
        files={"receipt": ("r.txt", b"x" * 11, "text/plain")},
    )
    after = await ui.http.get(filed.headers["location"])

    assert "The file is over the upload size limit." in after.text


async def test_an_employee_has_no_documents_page(ui: Ui) -> None:
    await ui.sign_in("employee")

    resp = await ui.http.get("/documents")

    assert "Your role doesn't include documents." in resp.text
