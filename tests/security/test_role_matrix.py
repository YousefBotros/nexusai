"""P5-08: the role x endpoint matrix, generated from the route table.

Every /api/v1 operation must appear in RULES, so a new route cannot ship without a decision.
For each operation, every role of organization A calls it with A's real resource ids: a role
without the permission gets 403 before anything runs; a role with it never gets 401 or 403.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from nexusai.core.constants import API_V1_PREFIX, ROLE_PERMISSIONS, Permission, RoleName
from tests.security.world import ROLES, World

PUBLIC = "public"
ANY_MEMBER = "any_member"

# Expected rule per operation, and a valid body where the permission is decided after the body
# is read (so a 422 cannot hide a missing 403).
RULES: dict[tuple[str, str], tuple[Permission | str, dict[str, Any] | None]] = {
    ("POST", "/auth/register"): (PUBLIC, None),
    ("POST", "/auth/token"): (PUBLIC, None),
    ("POST", "/auth/refresh"): (PUBLIC, None),
    ("POST", "/auth/logout"): (ANY_MEMBER, None),
    ("GET", "/auth/me"): (ANY_MEMBER, None),
    ("GET", "/users"): (Permission.USERS_READ, None),
    ("GET", "/departments"): (ANY_MEMBER, None),
    ("POST", "/departments"): (Permission.USERS_MANAGE, {"name": "Matrix"}),
    ("POST", "/users"): (
        Permission.USERS_MANAGE,
        {"email": "new@acme.example.com", "password": "x" * 12, "full_name": "New"},
    ),
    ("POST", "/documents"): (Permission.DOCUMENTS_WRITE, None),
    ("GET", "/documents"): (Permission.DOCUMENTS_WRITE, None),
    ("GET", "/documents/{document_id}"): (Permission.DOCUMENTS_WRITE, None),
    ("DELETE", "/documents/{document_id}"): (Permission.DOCUMENTS_WRITE, None),
    ("POST", "/documents/{document_id}/versions"): (Permission.DOCUMENTS_WRITE, None),
    ("GET", "/documents/{document_id}/status"): (Permission.DOCUMENTS_WRITE, None),
    ("POST", "/documents/{document_id}/retry"): (Permission.DOCUMENTS_WRITE, None),
    ("POST", "/documents/{document_id}/reindex"): (Permission.DOCUMENTS_WRITE, None),
    ("POST", "/documents/{document_id}/classification"): (
        Permission.DOCUMENTS_CLASSIFY,
        {"access_level": "ALL_EMPLOYEES", "lifecycle_status": "CURRENT", "reason": "review"},
    ),
    ("POST", "/answers"): (Permission.CHAT_USE, {"question": "What is the hotel limit?"}),
    ("POST", "/answers/stream"): (Permission.CHAT_USE, {"question": "What is the hotel limit?"}),
    ("GET", "/conversations"): (Permission.CHAT_USE, None),
    ("GET", "/conversations/{conversation_id}"): (Permission.CHAT_USE, None),
    ("POST", "/agent/runs"): (Permission.WORKFLOW_START, {"message": "hello"}),
    # Multipart: the JSON sample is a 422 for allowed roles, after the 403 check.
    ("POST", "/agent/runs/with-receipt"): (Permission.WORKFLOW_START, None),
    ("GET", "/reimbursements"): (Permission.WORKFLOW_START, None),
    # Visible to the requester and its approvers; anyone else gets 404, never 403.
    ("GET", "/reimbursements/{request_id}"): (ANY_MEMBER, None),
    ("POST", "/reimbursements/{request_id}/resume"): (ANY_MEMBER, None),
    # A run is readable by its owner and its approvers; anyone else gets 404, never 403.
    ("GET", "/agent/runs/{run_id}"): (ANY_MEMBER, None),
    ("GET", "/agent/runs/{run_id}/events"): (ANY_MEMBER, None),
    ("GET", "/approvals"): (Permission.WORKFLOW_APPROVE, None),
    ("POST", "/approvals/{approval_id}/decision"): (
        Permission.WORKFLOW_APPROVE,
        {"decision": "reject", "reason": "matrix test"},
    ),
    ("GET", "/audit-logs"): (Permission.AUDIT_READ, None),
    ("GET", "/security-events"): (Permission.AUDIT_READ, None),
    ("GET", "/usage/cost"): (Permission.USAGE_READ, None),
    ("GET", "/failed-tasks"): (Permission.TASKS_MANAGE, None),
    # An unknown id: a permitted caller gets 404, anyone else 403 first.
    ("POST", "/failed-tasks/{task_id}/replay"): (Permission.TASKS_MANAGE, None),
}


def operations(app: FastAPI) -> set[tuple[str, str]]:
    return {
        (method.upper(), path.removeprefix(API_V1_PREFIX))
        for path, item in app.openapi()["paths"].items()
        if path.startswith(API_V1_PREFIX)
        for method in item
    }


def url(path: str, world: World) -> str:
    return API_V1_PREFIX + re.sub(r"\{(\w+)\}", lambda m: world.ids()[m.group(1)], path)


def test_every_operation_has_a_rule(app: FastAPI) -> None:
    assert operations(app) == set(RULES)


def test_the_documented_permission_table_is_the_code_table() -> None:
    """Guards the table above against drifting from the matrix the app enforces."""
    granted = {p for perms in ROLE_PERMISSIONS.values() for p in perms}
    used = {rule for rule, _ in RULES.values() if isinstance(rule, Permission)}

    assert used <= granted


PROTECTED = sorted(op for op, (rule, _) in RULES.items() if rule != PUBLIC)


@pytest.mark.parametrize(("method", "path"), PROTECTED, ids=[f"{m} {p}" for m, p in PROTECTED])
async def test_each_role_reaches_exactly_what_its_permissions_allow(
    http: AsyncClient, world: World, method: str, path: str
) -> None:
    rule, body = RULES[(method, path)]
    outcomes = {}
    for role in ROLES:
        resp = await http.request(
            method, url(path, world), headers=world.acme[role].headers, json=body
        )
        outcomes[role] = resp.status_code

    for role, status in outcomes.items():
        allowed = rule == ANY_MEMBER or rule in ROLE_PERMISSIONS[RoleName(role)]
        if allowed:
            assert status not in (401, 403), (role, status)
        else:
            assert status == 403, (role, status)


@pytest.mark.parametrize(("method", "path"), PROTECTED, ids=[f"{m} {p}" for m, p in PROTECTED])
async def test_without_a_token_every_protected_operation_is_401(
    http: AsyncClient, world: World, method: str, path: str
) -> None:
    resp = await http.request(method, url(path, world), json=RULES[(method, path)][1])

    assert resp.status_code == 401
