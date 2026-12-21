"""The NexusAI web UI (P6-06). Pages: sign in, chat (streamed stages and verified answers),
expenses (start a claim with a receipt, resume a failed submission), approvals inbox, a live run
viewer, and documents (list and upload).

Security:
- The session cookie is HttpOnly + SameSite=Strict (+ Secure outside local dev) and holds only a
  random id; API tokens stay on the server (`sessions.py`).
- Every state-changing request needs the session's CSRF token, as a form field or the
  `X-CSRF-Token` header that HTMX sends from `hx-headers` (synchronizer token pattern).
- A strict Content-Security-Policy: scripts and styles only from this origin, no inline code,
  no framing. HTMX is configured not to inject styles or evaluate code.
- All API text is rendered through Jinja's autoescaping, including in streamed fragments.
- The UI hides links a role cannot use; the API still enforces every permission.
"""

import hmac
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Form, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from apps.ui.api_client import ApiClient, ApiError, SignedOut
from apps.ui.sessions import COOKIE_NAME, Session, SessionStore
from apps.ui.settings import UiSettings

HERE = Path(__file__).parent
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
STAGE_LABELS = {
    "rewrite": "Understanding the question",
    "retrieve": "Searching your documents",
    "rerank": "Ranking the best passages",
    "generate": "Writing the answer",
    "verify": "Checking every citation",
}
APPROVER_ROLES = {"manager", "dept_admin", "org_admin"}
DOCUMENT_ROLES = {"dept_admin", "org_admin"}


class LoginRequired(Exception):
    pass


class CsrfFailed(Exception):
    pass


def _sse(event: str, html: str) -> str:
    """One server-sent event whose data is an HTML fragment (one `data:` line per line)."""
    lines = html.splitlines() or [""]
    return f"event: {event}\n" + "".join(f"data: {line}\n" for line in lines) + "\n"


def create_app(
    settings: UiSettings | None = None, *, api_transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    settings = settings or UiSettings()
    store = SessionStore(timedelta(minutes=settings.session_ttl_minutes))
    api = ApiClient(
        settings.api_base_url, timeout_s=settings.api_timeout_seconds, transport=api_transport
    )
    templates = Jinja2Templates(directory=HERE / "templates")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        await api.aclose()

    app = FastAPI(title="NexusAI", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.sessions = store
    app.state.ui_settings = settings
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        if not request.url.path.startswith("/static"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # -- sessions, cookies, CSRF -----------------------------------------------------------

    def set_cookie(response: Response, session: Session) -> None:
        response.set_cookie(
            COOKIE_NAME,
            session.id,
            max_age=settings.session_ttl_minutes * 60,
            httponly=True,
            samesite="strict",
            secure=settings.cookie_secure,
            path="/",
        )

    def current(request: Request) -> Session | None:
        return store.get(request.cookies.get(COOKIE_NAME))

    def signed_in(request: Request) -> Session:
        session = current(request)
        if session is None or not session.signed_in:
            raise LoginRequired()
        return session

    User = Annotated[Session, Depends(signed_in)]

    async def csrf(request: Request) -> None:
        session = current(request)
        sent = request.headers.get("X-CSRF-Token")
        if sent is None:
            form = await request.form()
            value = form.get("csrf_token")
            sent = value if isinstance(value, str) else None
        if session is None or not sent or not hmac.compare_digest(sent, session.csrf):
            raise CsrfFailed()

    Csrf = Depends(csrf)

    @app.exception_handler(LoginRequired)
    @app.exception_handler(SignedOut)
    async def _to_login(request: Request, exc: Exception) -> Response:
        session = current(request)
        if session is not None:
            store.destroy(session.id)
        if request.headers.get("HX-Request"):
            return Response(status_code=204, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(CsrfFailed)
    async def _csrf_failed(request: Request, exc: CsrfFailed) -> Response:
        return HTMLResponse("The form expired. Reload the page and try again.", status_code=403)

    def page(request: Request, name: str, session: Session | None, **context: Any) -> HTMLResponse:
        roles = session.roles if session else set()
        return templates.TemplateResponse(
            request,
            name,
            {
                "session": session,
                "csrf": session.csrf if session else "",
                "hx_headers": json.dumps({"X-CSRF-Token": session.csrf if session else ""}),
                "can_approve": bool(roles & APPROVER_ROLES),
                "can_documents": bool(roles & DOCUMENT_ROLES),
                "flash": session.pop_flash() if session else None,
                **context,
            },
        )

    async def read_bounded(upload: UploadFile) -> bytes:
        content = await upload.read(settings.max_upload_bytes + 1)
        if len(content) > settings.max_upload_bytes:
            raise ApiError(413, "file_too_large", "The file is over the upload size limit.")
        return content

    def fragment(name: str, **context: Any) -> str:
        return templates.get_template(name).render(**context)

    # -- sign in and out --------------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> Response:
        session = current(request) or store.create()
        if session.signed_in:
            return RedirectResponse("/chat", status_code=303)
        response = page(request, "login.html", session)
        set_cookie(response, session)
        return response

    @app.post("/login", dependencies=[Csrf])
    async def login(
        request: Request,
        email: Annotated[str, Form(max_length=320)],
        password: Annotated[str, Form(max_length=1000)],
    ) -> Response:
        anonymous = current(request)
        assert anonymous is not None  # csrf() guarantees it
        try:
            tokens = await api.login(email, password)
        except ApiError as exc:
            message = (
                "Too many sign-in attempts. Wait a minute and try again."
                if exc.status == 429
                else "Email or password is incorrect."
            )
            return page(request, "login.html", anonymous, error=message, email=email)
        session = store.rotate(anonymous)
        session.access_token = tokens["access_token"]
        session.refresh_token = tokens.get("refresh_token")
        session.user = await api.call(session, "GET", "/auth/me")
        response = RedirectResponse("/chat", status_code=303)
        set_cookie(response, session)
        return response

    @app.post("/logout", dependencies=[Csrf])
    async def logout(session: User) -> Response:
        await api.logout(session)
        store.destroy(session.id)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(COOKIE_NAME, path="/")
        return response

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        """For the container health check (P10-01): the process answers. No session is created
        and the API is not called, so a probe neither fills the session store nor fails when
        the API is restarting."""
        return {"status": "ok"}

    @app.get("/")
    async def home() -> Response:
        return RedirectResponse("/chat", status_code=303)

    # -- chat -------------------------------------------------------------------------------

    @app.get("/chat", response_class=HTMLResponse)
    async def chat_page(request: Request, session: User) -> Response:
        return page(request, "chat.html", session)

    @app.post("/chat/new", dependencies=[Csrf])
    async def new_chat(session: User) -> Response:
        session.conversation_id = None
        return RedirectResponse("/chat", status_code=303)

    @app.post("/chat/ask", response_class=HTMLResponse, dependencies=[Csrf])
    async def ask(
        session: User, question: Annotated[str, Form(min_length=1, max_length=1000)]
    ) -> HTMLResponse:
        ticket = session.add_ticket(question)
        return HTMLResponse(fragment("partials/exchange.html", question=question, ticket=ticket))

    @app.get("/chat/stream/{ticket}")
    async def chat_stream(ticket: str, session: User) -> StreamingResponse:
        question = session.tickets.pop(ticket, None)
        return StreamingResponse(
            _chat_events(session, question),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def _chat_events(session: Session, question: str | None) -> AsyncIterator[str]:
        if question is None:
            yield _sse("answer", fragment("partials/error.html", message="This question expired."))
            yield _sse("done", "")
            return
        body: dict[str, Any] = {"question": question}
        if session.conversation_id:
            body["conversation_id"] = session.conversation_id
        try:
            async with api.stream(session, "POST", "/answers/stream", json=body) as events:
                async for event, data in events:
                    payload = json.loads(data)
                    if event == "stage":
                        label = STAGE_LABELS.get(payload.get("stage"), "Working")
                        yield _sse("stage", fragment("partials/stage.html", label=label))
                    elif event == "answer":
                        session.conversation_id = payload.get("conversation_id")
                        yield _sse("answer", fragment("partials/answer.html", answer=payload))
                    elif event == "error":
                        message = "The answer service is unavailable. Try again shortly."
                        yield _sse("answer", fragment("partials/error.html", message=message))
        except ApiError as exc:
            message = (
                "That question can't be processed. Please rephrase it."
                if exc.code == "input_rejected"
                else exc.message
            )
            yield _sse("answer", fragment("partials/error.html", message=message))
        except SignedOut:
            yield _sse("answer", fragment("partials/error.html", message="Please sign in again."))
        yield _sse("done", "")

    # -- expenses ---------------------------------------------------------------------------

    @app.get("/expenses", response_class=HTMLResponse)
    async def expenses_page(request: Request, session: User) -> Response:
        listing = await api.call(session, "GET", "/reimbursements", params={"size": 50})
        return page(request, "expenses.html", session, requests=listing["items"])

    @app.post("/expenses", dependencies=[Csrf])
    async def submit_expense(
        request: Request,
        session: User,
        message: Annotated[str, Form(min_length=1, max_length=2000)],
        receipt: UploadFile | None = None,
    ) -> Response:
        try:
            if receipt is not None and receipt.filename:
                content = await read_bounded(receipt)
                run = await api.call(
                    session,
                    "POST",
                    "/agent/runs/with-receipt",
                    data={"message": message},
                    files={"file": (receipt.filename, content, receipt.content_type)},
                )
            else:
                run = await api.call(session, "POST", "/agent/runs", json={"message": message})
        except ApiError as exc:
            session.flash = exc.message
            return RedirectResponse("/expenses", status_code=303)
        return RedirectResponse(f"/runs/{run['id']}", status_code=303)

    @app.post("/expenses/{request_id}/resume", dependencies=[Csrf])
    async def resume_expense(request_id: str, session: User) -> Response:
        try:
            result = await api.call(session, "POST", f"/reimbursements/{request_id}/resume")
            session.flash = (
                f"Submitted. ERP reference {result['request']['erp_id']}."
                if result["outcome"] == "completed"
                else "The ERP is still not accepting the request. Try again later."
            )
        except ApiError as exc:
            session.flash = exc.message
        return RedirectResponse("/expenses", status_code=303)

    # -- runs -------------------------------------------------------------------------------

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    async def run_page(request: Request, run_id: str, session: User) -> Response:
        try:
            run = await api.call(session, "GET", f"/agent/runs/{run_id}")
        except ApiError as exc:
            if exc.status == 404:
                return page(request, "missing.html", session, what="run")
            raise
        return page(request, "run.html", session, run=run)

    @app.get("/runs/{run_id}/stream")
    async def run_stream(run_id: str, session: User) -> StreamingResponse:
        return StreamingResponse(
            _run_events(session, run_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def _run_events(session: Session, run_id: str) -> AsyncIterator[str]:
        try:
            async with api.stream(session, "GET", f"/agent/runs/{run_id}/events") as events:
                async for event, data in events:
                    payload = json.loads(data)
                    if event == "step":
                        yield _sse("step", fragment("partials/step.html", step=payload))
                    elif event == "run":
                        yield _sse("run", fragment("partials/run_result.html", run=payload))
        except (ApiError, SignedOut):
            yield _sse("run", fragment("partials/error.html", message="This run is unavailable."))
        yield _sse("done", "")

    # -- approvals --------------------------------------------------------------------------

    @app.get("/approvals", response_class=HTMLResponse)
    async def approvals_page(request: Request, session: User) -> Response:
        try:
            approvals = await api.call(session, "GET", "/approvals")
        except ApiError as exc:
            if exc.status == 403:
                return page(request, "forbidden.html", session, what="approvals")
            raise
        return page(request, "approvals.html", session, approvals=approvals)

    @app.post("/approvals/{approval_id}/decide", response_class=HTMLResponse, dependencies=[Csrf])
    async def decide(
        approval_id: str,
        session: User,
        decision: Annotated[str, Form(pattern="^(approve|reject)$")],
        reason: Annotated[str | None, Form(max_length=500)] = None,
    ) -> HTMLResponse:
        try:
            run = await api.call(
                session,
                "POST",
                f"/approvals/{approval_id}/decision",
                json={"decision": decision, "reason": reason or None},
            )
        except ApiError as exc:
            return HTMLResponse(fragment("partials/decided.html", error=exc.message, run=None))
        return HTMLResponse(fragment("partials/decided.html", error=None, run=run))

    # -- documents --------------------------------------------------------------------------

    @app.get("/documents", response_class=HTMLResponse)
    async def documents_page(request: Request, session: User) -> Response:
        try:
            listing = await api.call(session, "GET", "/documents", params={"size": 100})
        except ApiError as exc:
            if exc.status == 403:
                return page(request, "forbidden.html", session, what="documents")
            raise
        departments = await api.call(session, "GET", "/departments")
        names = {d["id"]: d["name"] for d in departments}
        return page(
            request,
            "documents.html",
            session,
            documents=listing["items"],
            departments=departments,
            department_names=names,
        )

    @app.post("/documents", dependencies=[Csrf])
    async def upload_document(
        session: User,
        file: UploadFile,
        department_id: Annotated[str, Form()],
        classification: Annotated[str, Form()],
        document_type: Annotated[str, Form(min_length=1, max_length=64)],
        title: Annotated[str | None, Form(max_length=300)] = None,
    ) -> Response:
        try:
            content = await read_bounded(file)
        except ApiError as exc:
            session.flash = exc.message
            return RedirectResponse("/documents", status_code=303)
        data = {
            "department_id": department_id,
            "classification": classification,
            "document_type": document_type,
        }
        if title:
            data["title"] = title
        try:
            doc = await api.call(
                session,
                "POST",
                "/documents",
                data=data,
                files={"file": (file.filename or "upload", content, file.content_type)},
            )
            session.flash = (
                f"Uploaded \u201c{doc['title']}\u201d. "
                "It becomes searchable once a reviewer classifies it."
            )
        except ApiError as exc:
            session.flash = exc.message
        return RedirectResponse("/documents", status_code=303)

    return app
