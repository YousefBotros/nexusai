"""P10-05: the post-deploy smoke test, driven against a scripted API.

The live run happens against a deployment (P10-06); these check its decisions: the order of
steps, what counts as a failure, that the test document is always removed, and that nothing
secret is printed. The last test checks that every route the fake serves exists in the real
app, so the fake cannot drift from the contract it stands in for.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from scripts.smoke_cloud import DEPARTMENT, Credentials, Smoke, SmokeFailure, main

from nexusai.api.app import create_app
from nexusai.core.config import Settings

ENV = {
    "SMOKE_ADMIN_EMAIL": "admin@acmebank.example.com",
    "SMOKE_ADMIN_PASSWORD": "admin-secret-pw-123",
    "SMOKE_EMPLOYEE_EMAIL": "smoke@acmebank.example.com",
    "SMOKE_EMPLOYEE_PASSWORD": "employee-secret-pw-456",
}
TOKENS = {ENV["SMOKE_ADMIN_EMAIL"]: "tok-admin-xyz", ENV["SMOKE_EMPLOYEE_EMAIL"]: "tok-emp-xyz"}


class FakeApi:
    """The API as the smoke test sees it. Each knob breaks one step."""

    ROUTES = [
        ("GET", "/health/ready"),
        ("POST", "/api/v1/auth/token"),
        ("GET", "/api/v1/departments"),
        ("POST", "/api/v1/departments"),
        ("POST", "/api/v1/users"),
        ("POST", "/api/v1/documents"),
        ("POST", "/api/v1/documents/{document_id}/classification"),
        ("GET", "/api/v1/documents/{document_id}"),
        ("DELETE", "/api/v1/documents/{document_id}"),
        ("POST", "/api/v1/answers"),
        ("POST", "/api/v1/agent/runs"),
        ("POST", "/api/v1/approvals/{approval_id}/decision"),
        ("GET", "/api/v1/reimbursements"),
    ]

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.departments: list[dict[str, str]] = [{"id": str(uuid.uuid4()), "name": DEPARTMENT}]
        self.employee_exists = False
        self.documents: dict[str, str] = {}  # id -> text
        self.ingestion = ["QUEUED", "PROCESSING", "READY"]
        self.answer_status = "answered"
        self.cite_document = True
        self.run_status = "awaiting_approval"
        self.erp_status = "submitted"
        self.run_id = str(uuid.uuid4())
        self.claims: list[dict[str, str]] = []  # what the ERP and duplicate rule see

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        template = self._template(method, path)
        self.calls.append((method, template))
        if template not in ("/health/ready", "/api/v1/auth/token"):
            assert request.headers.get("authorization", "").startswith("Bearer tok-")
        handler = getattr(self, "_" + re.sub(r"\W+", "_", f"{method} {template}").strip("_"))
        result: httpx.Response = handler(request)
        return result

    def _template(self, method: str, path: str) -> str:
        for m, template in self.ROUTES:
            pattern = re.sub(r"\{[^}]+\}", "[^/]+", template)
            if m == method and re.fullmatch(pattern, path):
                return template
        raise AssertionError(f"unexpected {method} {path}")

    def _who(self, request: httpx.Request) -> str:
        token = request.headers["authorization"].removeprefix("Bearer ")
        return "admin" if token == "tok-admin-xyz" else "employee"

    # -- handlers -------------------------------------------------------------------------------
    def _GET_health_ready(self, _: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ready"})

    def _POST_api_v1_auth_token(self, request: httpx.Request) -> httpx.Response:
        form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
        email = httpx.URL("?" + f"e={form['username']}").params["e"]
        return httpx.Response(200, json={"access_token": TOKENS[email], "token_type": "bearer"})

    def _GET_api_v1_departments(self, _: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=self.departments)

    def _POST_api_v1_departments(self, request: httpx.Request) -> httpx.Response:
        dept = {"id": str(uuid.uuid4()), "name": __import__("json").loads(request.content)["name"]}
        self.departments.append(dept)
        return httpx.Response(201, json=dept)

    def _POST_api_v1_users(self, _: httpx.Request) -> httpx.Response:
        if self.employee_exists:
            return httpx.Response(409, json={"error": {"code": "conflict"}})
        self.employee_exists = True
        return httpx.Response(201, json={"id": str(uuid.uuid4())})

    def _POST_api_v1_documents(self, request: httpx.Request) -> httpx.Response:
        assert self._who(request) == "admin"
        doc_id = str(uuid.uuid4())
        self.documents[doc_id] = request.content.decode(errors="replace")
        return httpx.Response(201, json={"id": doc_id})

    def _POST_api_v1_documents_document_id_classification(self, _: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    def _GET_api_v1_documents_document_id(self, _: httpx.Request) -> httpx.Response:
        status = self.ingestion.pop(0) if len(self.ingestion) > 1 else self.ingestion[0]
        return httpx.Response(200, json={"latest_version": {"ingestion_status": status}})

    def _DELETE_api_v1_documents_document_id(self, request: httpx.Request) -> httpx.Response:
        self.documents.pop(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(204)

    def _POST_api_v1_answers(self, request: httpx.Request) -> httpx.Response:
        assert self._who(request) == "employee"
        (doc_id, text) = next(iter(self.documents.items()))
        word = re.search(r"is (lantern-\w+)", text)
        assert word is not None
        return httpx.Response(
            200,
            json={
                "status": self.answer_status,
                "reason": None,
                "answer": f"The code word is {word.group(1)}.",
                "citations": [{"document_id": doc_id if self.cite_document else "other"}],
            },
        )

    def _POST_api_v1_agent_runs(self, request: httpx.Request) -> httpx.Response:
        """Applies the duplicate rule (same date, category, amount): a refused claim ends the
        run without asking for approval."""
        assert self._who(request) == "employee"
        message = json.loads(request.content)["message"]
        found = re.search(r"(\d+\.\d{2}) USD on (\d{4}-\d{2}-\d{2})", message)
        assert found is not None
        amount, day = found.groups()
        self.run_id = str(uuid.uuid4())
        if any(c["amount"] == amount and c["expense_date"] == day for c in self.claims):
            return httpx.Response(
                201, json={"id": self.run_id, "status": "failed", "approvals": []}
            )
        self.claims.append(
            {"run_id": self.run_id, "amount": amount, "expense_date": day, "erp_id": "ERP-1"}
        )
        approvals = [{"id": str(uuid.uuid4()), "status": "pending"}]
        return httpx.Response(
            201, json={"id": self.run_id, "status": self.run_status, "approvals": approvals}
        )

    def _POST_api_v1_approvals_approval_id_decision(self, request: httpx.Request) -> httpx.Response:
        assert self._who(request) == "admin"
        return httpx.Response(200, json={"id": self.run_id, "status": "completed"})

    def _GET_api_v1_reimbursements(self, _: httpx.Request) -> httpx.Response:
        items = [{**c, "status": self.erp_status} for c in reversed(self.claims)]
        return httpx.Response(200, json={"items": items})


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def smoke(fake: FakeApi, log: list[str]) -> Smoke:
    clock = FakeClock()
    return Smoke(
        httpx.Client(transport=httpx.MockTransport(fake), base_url="https://api.test"),
        Credentials.from_env(ENV),
        log=log.append,
        sleep=clock.sleep,
        clock=clock,
        ingest_timeout=30,
    )


def test_a_healthy_deployment_passes_every_step_and_leaves_no_document() -> None:
    fake, log = FakeApi(), []

    smoke(fake, log).run()

    steps = [template for _, template in fake.calls]
    order = [
        "/api/v1/documents",
        "/api/v1/documents/{document_id}/classification",
        "/api/v1/answers",
        "/api/v1/reimbursements",  # today's amounts, so the claim is never a duplicate
        "/api/v1/agent/runs",
        "/api/v1/approvals/{approval_id}/decision",
        "/api/v1/reimbursements",
    ]
    assert [s for s in steps if s in order] == order
    assert fake.calls[-1] == ("DELETE", "/api/v1/documents/{document_id}")
    assert fake.documents == {}
    assert log[-1].startswith("smoke: PASS")


def test_two_runs_on_the_same_day_both_pass_the_duplicate_rule() -> None:
    fake, log = FakeApi(), []

    smoke(fake, log).run()
    smoke(fake, log).run()

    assert len(fake.claims) == 2
    assert fake.claims[0]["amount"] != fake.claims[1]["amount"]


def test_an_amount_already_claimed_today_is_never_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, log = FakeApi(), []
    today = datetime.now(UTC).date().isoformat()
    fake.claims = [
        {"run_id": "old", "amount": f"{c / 100:.2f}", "expense_date": today, "erp_id": "E"}
        for c in range(1000, 2499)  # every amount but 24.99
    ]
    s = smoke(fake, log)
    s.sign_in("employee")

    assert s.fresh_amount(today) == "24.99"


@pytest.mark.parametrize(
    ("knob", "value", "step"),
    [
        ("answer_status", "abstained", "ask"),
        ("cite_document", False, "ask"),
        ("ingestion", ["FAILED"], "ingestion"),
        ("ingestion", ["PROCESSING"], "ingestion"),  # never finishes: times out
        ("run_status", "completed", "claim"),  # no approval was asked for
        ("erp_status", "submission_retrying", "erp"),
    ],
)
def test_a_broken_step_fails_the_run_and_the_document_is_still_removed(
    knob: str, value: Any, step: str
) -> None:
    fake, log = FakeApi(), []
    setattr(fake, knob, value)

    with pytest.raises(SmokeFailure) as failure:
        smoke(fake, log).run()

    assert failure.value.step == step
    assert fake.documents == {}


def test_without_the_department_the_run_says_to_run_setup() -> None:
    fake, log = FakeApi(), []
    fake.departments = []

    with pytest.raises(SmokeFailure, match="run setup first"):
        smoke(fake, log).run()


def test_setup_creates_the_department_and_the_employee_once() -> None:
    fake, log = FakeApi(), []
    fake.departments = []

    smoke(fake, log).setup()
    smoke(fake, log).setup()  # again: the department is found, the employee exists (409)

    assert [d["name"] for d in fake.departments] == [DEPARTMENT]
    assert fake.calls.count(("POST", "/api/v1/departments")) == 1
    assert fake.employee_exists


def test_nothing_secret_is_printed(capsys: pytest.CaptureFixture[str]) -> None:
    fake, log = FakeApi(), []
    fake.erp_status = "failed"
    with pytest.raises(SmokeFailure) as failure:
        smoke(fake, log).run()

    printed = " ".join([*log, str(failure.value)])
    for secret in [*TOKENS.values(), ENV["SMOKE_ADMIN_PASSWORD"], ENV["SMOKE_EMPLOYEE_PASSWORD"]]:
        assert secret not in printed


def test_missing_credentials_are_named_and_fail_the_command(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ENV:
        monkeypatch.delenv(name, raising=False)

    assert main(["run", "https://api.test"]) == 1
    assert "SMOKE_ADMIN_PASSWORD" in capsys.readouterr().err


def test_every_route_the_smoke_test_uses_exists_in_the_api(settings: Settings) -> None:
    paths = create_app(settings, readiness_checks={}).openapi()["paths"]
    real = {(m.upper(), p) for p, ops in paths.items() for m in ops} | {("GET", "/health/ready")}

    assert set(FakeApi.ROUTES) <= real
