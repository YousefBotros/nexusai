"""Load scenarios (P7-07): login, ask, file an expense, upload, approve.

    locust -f tests/load/locustfile.py --host http://localhost:8300

Run against `tests.load.stack` on a database seeded by `tests.load.seed`. Each employee signs
in once, then mostly asks questions and sometimes files a small travel meal (under the receipt
threshold, so it goes to approval; the amount changes each time, as identical claims are
refused). One approver lists pending approvals, approves them, and
uploads a document now and then. A re-login task keeps the token endpoint (Argon2) in the mix.
"""

from __future__ import annotations

import itertools
import threading
import uuid
from typing import Any

from locust import HttpUser, between, task

from tests.load.seed import APPROVER_EMAIL, PASSWORD, employee_email

QUESTIONS = (
    "What is the daily limit for travel meals?",
    "Do I need a receipt for a taxi?",
    "How long do I have to submit an expense claim?",
    "Who approves claims above $3,000?",
)
_next_employee = itertools.count()
_lock = threading.Lock()


class Member(HttpUser):
    abstract = True
    email = ""
    token = ""

    def login(self) -> None:
        with self.client.post(
            "/api/v1/auth/token",
            data={"username": self.email, "password": PASSWORD},
            name="login",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                self.token = resp.json()["access_token"]
            else:
                resp.failure(f"login {resp.status_code}")

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


class Employee(Member):
    weight = 20
    wait_time = between(1, 3)

    def on_start(self) -> None:
        self.filed = 0
        with _lock:
            self.email = employee_email(next(_next_employee))
        self.login()

    @task(12)
    def ask(self) -> None:
        question = QUESTIONS[hash(self.email) % len(QUESTIONS)]
        with self.client.post(
            "/api/v1/answers",
            json={"question": question},
            headers=self.headers,
            name="ask",
            catch_response=True,
        ) as resp:
            if resp.status_code != 200 or resp.json().get("status") != "answered":
                resp.failure(f"ask {resp.status_code}")

    @task(3)
    def file_expense(self) -> None:
        # A different amount each time: the rules reject an identical claim as a duplicate.
        self.filed += 1
        amount = f"{5 + self.filed % 1900 / 100:.2f}"
        with self.client.post(
            "/api/v1/agent/runs",
            json={
                "message": f"Please file my travel meal expense: {amount} USD, dinner on a trip."
            },
            headers=self.headers,
            name="file expense",
            catch_response=True,
        ) as resp:
            if resp.status_code != 201 or resp.json().get("status") != "awaiting_approval":
                resp.failure(f"file expense {resp.status_code}")

    @task(1)
    def relogin(self) -> None:
        self.login()


class Approver(Member):
    fixed_count = 1
    wait_time = between(1, 2)
    department_id = ""

    def on_start(self) -> None:
        self.email = APPROVER_EMAIL
        self.login()
        resp = self.client.get("/api/v1/departments", headers=self.headers, name="departments")
        self.department_id = next(d["id"] for d in resp.json() if d["name"] == "Finance")

    @task(6)
    def approve(self) -> None:
        resp = self.client.get("/api/v1/approvals", headers=self.headers, name="list approvals")
        pending: list[dict[str, Any]] = resp.json() if resp.status_code == 200 else []
        for approval in pending[:5]:
            self.client.post(
                f"/api/v1/approvals/{approval['id']}/decision",
                json={"decision": "approve"},
                headers=self.headers,
                name="approve",
            )

    @task(1)
    def upload(self) -> None:
        body = f"Load test note {uuid.uuid4()}.\nMeals are reimbursed with a receipt.\n"
        self.client.post(
            "/api/v1/documents",
            data={
                "department_id": self.department_id,
                "classification": "INTERNAL",
                "document_type": "note",
            },
            files={"file": ("note.txt", body.encode(), "text/plain")},
            headers=self.headers,
            name="upload",
        )
