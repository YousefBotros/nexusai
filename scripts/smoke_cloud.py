"""Post-deploy smoke test (P10-05): sign in, upload, ask, get a cited answer, claim an expense,
approve it, and see it reach the ERP. Runs against a deployed API over HTTPS.

It needs an organization with an expense policy (AcmeBank, `nexusai/policies/data`) and two
dedicated accounts in it: an org admin, who uploads and approves, and an employee, who asks
and claims. `setup` creates the employee and a "Smoke checks" department once; `run` leaves
nothing behind but the approved claim, which is the audit trail of the check.

Each run makes real provider calls: one embedding of a short document (Jina) and a handful of
short model calls (Gemini), well under a cent.

    export SMOKE_ADMIN_EMAIL=... SMOKE_ADMIN_PASSWORD=...
    export SMOKE_EMPLOYEE_EMAIL=... SMOKE_EMPLOYEE_PASSWORD=...
    python scripts/smoke_cloud.py setup https://<api>
    python scripts/smoke_cloud.py run https://<api> --ui https://<ui>

Exit code 0 only if every step passed. Output names steps, status codes and error codes; never
tokens, passwords or document text.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx

DEPARTMENT = "Smoke checks"
SUBMITTED = {"submitted", "completed"}


class SmokeFailure(Exception):
    def __init__(self, step: str, detail: str) -> None:
        super().__init__(f"{step}: {detail}")
        self.step = step


@dataclass(frozen=True)
class Account:
    email: str
    password: str


@dataclass(frozen=True)
class Credentials:
    admin: Account
    employee: Account

    @classmethod
    def from_env(cls, env: dict[str, str]) -> Credentials:
        missing = [
            name
            for name in (
                "SMOKE_ADMIN_EMAIL",
                "SMOKE_ADMIN_PASSWORD",
                "SMOKE_EMPLOYEE_EMAIL",
                "SMOKE_EMPLOYEE_PASSWORD",
            )
            if not env.get(name)
        ]
        if missing:
            raise SmokeFailure("configuration", f"missing {', '.join(missing)}")
        return cls(
            Account(env["SMOKE_ADMIN_EMAIL"], env["SMOKE_ADMIN_PASSWORD"]),
            Account(env["SMOKE_EMPLOYEE_EMAIL"], env["SMOKE_EMPLOYEE_PASSWORD"]),
        )


def _expect(step: str, resp: httpx.Response, *codes: int) -> Any:
    if resp.status_code not in codes:
        code = ""
        with contextlib.suppress(ValueError):  # not JSON: the status code says enough
            code = resp.json().get("error", {}).get("code", "")
        raise SmokeFailure(step, f"HTTP {resp.status_code} {code}".rstrip())
    return resp.json() if resp.content else None


class Smoke:
    def __init__(
        self,
        api: httpx.Client,
        credentials: Credentials,
        *,
        log: Callable[[str], None] = print,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        ingest_timeout: float = 300.0,
        poll_every: float = 3.0,
    ) -> None:
        self.api = api
        self.credentials = credentials
        self.log = log
        self.sleep = sleep
        self.clock = clock
        self.ingest_timeout = ingest_timeout
        self.poll_every = poll_every
        self._tokens: dict[str, dict[str, str]] = {}

    # -- helpers ----------------------------------------------------------------------------------
    def _headers(self, who: str) -> dict[str, str]:
        return self._tokens[who]

    def sign_in(self, who: str) -> None:
        account: Account = getattr(self.credentials, who)
        body = _expect(
            f"sign in ({who})",
            self.api.post(
                "/api/v1/auth/token",
                data={"username": account.email, "password": account.password},
            ),
            200,
        )
        self._tokens[who] = {"Authorization": f"Bearer {body['access_token']}"}

    def department_id(self, *, create: bool) -> str:
        listed = _expect(
            "departments", self.api.get("/api/v1/departments", headers=self._headers("admin")), 200
        )
        for department in listed:
            if department["name"] == DEPARTMENT:
                return str(department["id"])
        if not create:
            raise SmokeFailure("departments", f"no '{DEPARTMENT}' department: run setup first")
        created = _expect(
            "create department",
            self.api.post(
                "/api/v1/departments", headers=self._headers("admin"), json={"name": DEPARTMENT}
            ),
            201,
        )
        return str(created["id"])

    # -- setup ------------------------------------------------------------------------------------
    def setup(self) -> None:
        self.sign_in("admin")
        department = self.department_id(create=True)
        employee = self.credentials.employee
        resp = self.api.post(
            "/api/v1/users",
            headers=self._headers("admin"),
            json={
                "email": employee.email,
                "password": employee.password,
                "full_name": "Smoke Check Employee",
                "roles": ["employee"],
                "department_id": department,
            },
        )
        _expect("create employee", resp, 201, 409)  # 409: it exists already
        self.sign_in("employee")
        self.log("smoke: setup done")

    # -- run --------------------------------------------------------------------------------------
    def run(self) -> None:
        started = self.clock()
        ready = _expect("readiness", self.api.get("/health/ready"), 200)
        if ready.get("status") != "ready":
            raise SmokeFailure("readiness", f"status {ready.get('status')}")
        self.log("smoke: api ready")

        self.sign_in("admin")
        self.sign_in("employee")
        self.log("smoke: signed in (admin, employee)")

        marker = secrets.token_hex(4)
        code_word = f"lantern-{secrets.token_hex(3)}"
        document_id: str | None = None
        try:
            document_id = self.upload(marker, code_word)
            self.wait_until_indexed(document_id)
            self.ask(marker, code_word, document_id)
            self.claim_and_approve()
        finally:
            if document_id is not None:
                resp = self.api.delete(
                    f"/api/v1/documents/{document_id}", headers=self._headers("admin")
                )
                _expect("clean up", resp, 204, 200, 404)
                self.log("smoke: test document deleted")
        self.log(f"smoke: PASS in {self.clock() - started:.0f}s")

    def upload(self, marker: str, code_word: str) -> str:
        department = self.department_id(create=False)
        text = (
            f"Smoke check {marker}.\n\n"
            f"The code word for smoke check {marker} is {code_word}. "
            "This short note exists only to verify a deployment and is deleted afterwards.\n"
        )
        created = _expect(
            "upload",
            self.api.post(
                "/api/v1/documents",
                headers=self._headers("admin"),
                files={"file": (f"smoke-{marker}.txt", text.encode(), "text/plain")},
                data={
                    "department_id": department,
                    "classification": "INTERNAL",
                    "document_type": "notice",
                    "title": f"Smoke check {marker}",
                },
            ),
            201,
        )
        document_id = str(created["id"])
        _expect(
            "classify",
            self.api.post(
                f"/api/v1/documents/{document_id}/classification",
                headers=self._headers("admin"),
                json={
                    "access_level": "ALL_EMPLOYEES",
                    "lifecycle_status": "CURRENT",
                    "reason": "Deployment smoke check",
                },
            ),
            200,
        )
        self.log("smoke: uploaded and classified")
        return document_id

    def wait_until_indexed(self, document_id: str) -> None:
        deadline = self.clock() + self.ingest_timeout
        while True:
            doc = _expect(
                "ingestion",
                self.api.get(f"/api/v1/documents/{document_id}", headers=self._headers("admin")),
                200,
            )
            status = (doc.get("latest_version") or {}).get("ingestion_status")
            if status == "READY":
                self.log("smoke: indexed")
                return
            if status == "FAILED":
                raise SmokeFailure("ingestion", "the document failed to ingest")
            if self.clock() >= deadline:
                raise SmokeFailure("ingestion", f"still {status} after {self.ingest_timeout:.0f}s")
            self.sleep(self.poll_every)

    def ask(self, marker: str, code_word: str, document_id: str) -> None:
        answer = _expect(
            "ask",
            self.api.post(
                "/api/v1/answers",
                headers=self._headers("employee"),
                json={"question": f"What is the code word for smoke check {marker}?"},
            ),
            200,
        )
        if answer["status"] != "answered":
            raise SmokeFailure("ask", f"status {answer['status']} ({answer.get('reason')})")
        if document_id not in {c["document_id"] for c in answer["citations"]}:
            raise SmokeFailure("ask", "the answer does not cite the uploaded document")
        if code_word not in (answer.get("answer") or ""):
            raise SmokeFailure("ask", "the answer does not contain the code word")
        self.log("smoke: answered with a citation")

    def fresh_amount(self, today: str) -> str:
        """An amount no claim of the employee's for today already has: the duplicate rule
        refuses a second claim with the same date, category and amount, and every run files
        one. Kept under the $25 receipt threshold."""
        claims = _expect(
            "claims so far",
            self.api.get(
                "/api/v1/reimbursements", headers=self._headers("employee"), params={"size": 100}
            ),
            200,
        )
        taken = {
            f"{Decimal(str(r['amount'])):.2f}"
            for r in claims["items"]
            if r.get("expense_date") == today
        }
        choices = [f"{cents / 100:.2f}" for cents in range(1000, 2500)]
        free = [amount for amount in choices if amount not in taken]
        if not free:
            raise SmokeFailure("claim", "no unused amount left for today")
        return secrets.choice(free)

    def claim_and_approve(self) -> None:
        today = datetime.now(UTC).date().isoformat()
        amount = self.fresh_amount(today)
        run = _expect(
            "claim",
            self.api.post(
                "/api/v1/agent/runs",
                headers=self._headers("employee"),
                json={
                    "message": (
                        f"Please submit my taxi expense: {amount} USD on {today}, "
                        "a taxi from the airport to the client office."
                    )
                },
            ),
            201,
        )
        pending = [a for a in run["approvals"] if a["status"] == "pending"]
        if run["status"] != "awaiting_approval" or not pending:
            raise SmokeFailure("claim", f"run is {run['status']}, not awaiting approval")
        self.log("smoke: claim awaiting approval")

        decided = _expect(
            "approve",
            self.api.post(
                f"/api/v1/approvals/{pending[0]['id']}/decision",
                headers=self._headers("admin"),
                json={"decision": "approve", "reason": "Deployment smoke check"},
            ),
            200,
        )
        if decided["status"] != "completed":
            raise SmokeFailure("approve", f"run is {decided['status']} after approval")

        claims = _expect(
            "erp",
            self.api.get("/api/v1/reimbursements", headers=self._headers("employee")),
            200,
        )
        mine = [r for r in claims["items"] if r.get("run_id") == run["id"]]
        if not mine or mine[0]["status"] not in SUBMITTED or not mine[0].get("erp_id"):
            state = mine[0]["status"] if mine else "missing"
            raise SmokeFailure("erp", f"the claim is {state}, not submitted to the ERP")
        self.log("smoke: approved and submitted to the ERP")


def check_ui(ui: httpx.Client) -> None:
    resp = ui.get("/login")
    if resp.status_code != 200:
        raise SmokeFailure("ui", f"sign-in page answered HTTP {resp.status_code}")
    print("smoke: ui ok")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("command", choices=["setup", "run"])
    parser.add_argument("api_url")
    parser.add_argument("--ui", dest="ui_url")
    args = parser.parse_args(argv)
    try:
        credentials = Credentials.from_env(dict(os.environ))
        with httpx.Client(base_url=args.api_url, timeout=60.0) as api:
            smoke = Smoke(api, credentials)
            if args.command == "setup":
                smoke.setup()
            else:
                smoke.run()
        if args.ui_url:
            with httpx.Client(base_url=args.ui_url, timeout=30.0) as ui:
                check_ui(ui)
    except SmokeFailure as failure:
        print(f"smoke: FAIL at {failure}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"smoke: FAIL: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
