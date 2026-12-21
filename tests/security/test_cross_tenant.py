"""P5-08: nothing of organization A is reachable from organization B.

B's org admin holds every permission in B, so a refusal here can only come from tenant scoping.
Resource routes answer 404 (never 403: existence is not revealed), lists show nothing of A, and
retrieval never puts A's text in a prompt for B.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.db.models.agent import Approval
from nexusai.db.models.document import Document
from nexusai.db.models.reimbursement import ReimbursementRequest
from tests.security.test_role_matrix import RULES, url
from tests.security.world import CHUNK_TEXT, World

WITH_IDS = sorted(op for op in RULES if "{" in op[1])


@pytest.mark.parametrize(("method", "path"), WITH_IDS, ids=[f"{m} {p}" for m, p in WITH_IDS])
async def test_every_route_with_an_id_hides_the_other_tenants_resource(
    http: AsyncClient, world: World, method: str, path: str
) -> None:
    body = RULES[(method, path)][1]
    if path.startswith("/documents/") and path.endswith("/versions"):
        files: Any = {"file": ("x.txt", b"hello", "text/plain")}
        resp = await http.request(
            method, url(path, world), headers=world.globex["org_admin"].headers, files=files
        )
    else:
        resp = await http.request(
            method, url(path, world), headers=world.globex["org_admin"].headers, json=body
        )

    assert resp.status_code == 404, resp.text


async def test_failed_cross_tenant_writes_change_nothing(
    http: AsyncClient, session: AsyncSession, world: World
) -> None:
    for method, path in WITH_IDS:
        await http.request(
            method,
            url(path, world),
            headers=world.globex["org_admin"].headers,
            json=RULES[(method, path)][1],
        )

    assert await session.get(Document, world.document_id) is not None
    approval = await session.get(Approval, uuid.UUID(world.approval_id))
    assert approval is not None and approval.status == "pending"
    reimbursement = await session.get(ReimbursementRequest, uuid.UUID(world.request_id))
    assert reimbursement is not None and reimbursement.status == "draft"


@pytest.mark.parametrize(
    "path",
    [
        "/users",
        "/departments",
        "/documents",
        "/conversations",
        "/approvals",
        "/reimbursements",
        "/audit-logs",
        "/security-events",
    ],
)
async def test_lists_show_nothing_of_the_other_tenant(
    http: AsyncClient, world: World, path: str
) -> None:
    resp = await http.get("/api/v1" + path, headers=world.globex["org_admin"].headers)

    assert resp.status_code == 200
    text = resp.text
    acme_ids = [str(t.user_id) for t in world.acme.values()] + list(world.ids().values())
    assert not [i for i in acme_ids if i in text]
    assert "acme.example.com" not in text


async def test_retrieval_never_puts_the_other_tenants_text_in_a_prompt(
    http: AsyncClient, world: World
) -> None:
    before = len(world.llm.calls)

    resp = await http.post(
        "/api/v1/answers",
        headers=world.globex["employee"].headers,
        json={"question": "What is the hotel limit?"},
    )

    assert resp.json()["status"] == "abstained"
    assert resp.json()["citations"] == []
    assert all(CHUNK_TEXT not in user for _, user, _ in world.llm.calls[before:])


async def test_a_conversation_id_from_the_other_tenant_cannot_be_continued(
    http: AsyncClient, world: World
) -> None:
    for path, body in [
        ("/api/v1/answers", {"question": "and then?", "conversation_id": world.conversation_id}),
        ("/api/v1/agent/runs", {"message": "and then?", "conversation_id": world.conversation_id}),
    ]:
        resp = await http.post(path, headers=world.globex["org_admin"].headers, json=body)
        assert resp.status_code == 404, (path, resp.text)
