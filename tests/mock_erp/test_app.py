"""P6-01: the mock ERP keeps its idempotency and failure promises."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from apps.mock_erp.app import ErpSettings, create_app
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

KEY = {"X-API-Key": "key-a"}
OTHER = {"X-API-Key": "key-b"}
BODY: dict[str, Any] = {
    "external_ref": "REQ-1",
    "employee_ref": "emp-1",
    "category": "Hotel (domestic)",
    "amount": "180.00",
    "currency": "USD",
    "expense_date": "2026-11-03",
    "description": "Client visit",
}


@pytest.fixture
def app() -> FastAPI:
    return create_app(ErpSettings(api_keys="key-a,key-b", seed=7))


@pytest.fixture
async def erp(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://erp") as client:
        yield client


def idem(key: str, headers: dict[str, str] = KEY) -> dict[str, str]:
    return {**headers, "Idempotency-Key": key}


async def test_a_create_returns_the_stored_record(erp: AsyncClient) -> None:
    resp = await erp.post("/reimbursements", headers=idem("k1"), json=BODY)

    assert resp.status_code == 201
    record = resp.json()
    assert record["status"] == "received"
    assert (await erp.get(f"/reimbursements/{record['id']}", headers=KEY)).json() == record


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}], ids=["missing", "wrong"])
async def test_every_route_needs_a_valid_api_key(erp: AsyncClient, headers: dict[str, str]) -> None:
    created = await erp.post("/reimbursements", headers=idem("k1", headers), json=BODY)
    read = await erp.get("/reimbursements/ERP-X", headers=headers)

    assert created.status_code == read.status_code == 401


async def test_a_create_without_an_idempotency_key_is_refused(erp: AsyncClient) -> None:
    resp = await erp.post("/reimbursements", headers=KEY, json=BODY)

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "idempotency_key_required"


async def test_repeating_a_key_returns_the_first_record_and_creates_nothing(
    erp: AsyncClient,
) -> None:
    first = await erp.post("/reimbursements", headers=idem("k1"), json=BODY)
    again = await erp.post("/reimbursements", headers=idem("k1"), json=BODY)

    assert again.status_code == 200
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json() == first.json()
    found = await erp.get("/reimbursements", headers=KEY, params={"external_ref": "REQ-1"})
    assert len(found.json()) == 1


async def test_reusing_a_key_for_a_different_request_is_409(erp: AsyncClient) -> None:
    await erp.post("/reimbursements", headers=idem("k1"), json=BODY)

    resp = await erp.post("/reimbursements", headers=idem("k1"), json={**BODY, "amount": "999.00"})

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "idempotency_conflict"


async def test_clients_never_see_each_others_records_or_keys(erp: AsyncClient) -> None:
    mine = (await erp.post("/reimbursements", headers=idem("k1"), json=BODY)).json()

    theirs = await erp.post("/reimbursements", headers=idem("k1", OTHER), json=BODY)

    assert theirs.status_code == 201
    assert theirs.json()["id"] != mine["id"]
    assert (await erp.get(f"/reimbursements/{mine['id']}", headers=OTHER)).status_code == 404


async def test_a_clean_failure_stores_nothing(app: FastAPI, erp: AsyncClient) -> None:
    app.state.behaviour.fail_next = 1

    failed = await erp.post("/reimbursements", headers=idem("k1"), json=BODY)
    retried = await erp.post("/reimbursements", headers=idem("k1"), json=BODY)

    assert failed.status_code == 503
    assert retried.status_code == 201


async def test_a_lost_reply_still_stores_and_a_retry_with_the_same_key_finds_it(
    app: FastAPI, erp: AsyncClient
) -> None:
    app.state.behaviour.lose_next = 1

    lost = await erp.post("/reimbursements", headers=idem("k1"), json=BODY)
    retried = await erp.post("/reimbursements", headers=idem("k1"), json=BODY)

    assert lost.status_code == 503
    assert retried.status_code == 200  # the record the lost reply would have returned
    found = await erp.get("/reimbursements", headers=KEY, params={"external_ref": "REQ-1"})
    assert [r["id"] for r in found.json()] == [retried.json()["id"]]


async def test_cancel_is_idempotent(erp: AsyncClient) -> None:
    record = (await erp.post("/reimbursements", headers=idem("k1"), json=BODY)).json()

    first = await erp.post(f"/reimbursements/{record['id']}/cancel", headers=KEY)
    second = await erp.post(f"/reimbursements/{record['id']}/cancel", headers=KEY)

    assert first.json()["status"] == second.json()["status"] == "cancelled"
    assert first.json()["cancelled_at"] == second.json()["cancelled_at"]


async def test_cancelling_an_unknown_record_is_404(erp: AsyncClient) -> None:
    resp = await erp.post("/reimbursements/ERP-NOPE/cancel", headers=KEY)

    assert resp.status_code == 404


async def test_the_failure_rate_is_honoured() -> None:
    app = create_app(ErpSettings(api_keys="key-a", failure_rate=0.5, seed=1))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://erp") as erp:
        statuses = [
            (await erp.post("/reimbursements", headers=idem(f"k{i}"), json=BODY)).status_code
            for i in range(200)
        ]

    assert 60 < statuses.count(503) < 140
    assert statuses.count(503) + statuses.count(201) == 200


async def test_failure_behaviour_can_be_changed_at_runtime(app: FastAPI, erp: AsyncClient) -> None:
    resp = await erp.post("/_control", headers=KEY, json={"fail_next": 2, "latency_ms": 0})

    assert resp.status_code == 200
    assert app.state.behaviour.fail_next == 2


def test_an_app_without_api_keys_refuses_to_start() -> None:
    with pytest.raises(ValueError):
        create_app(ErpSettings(api_keys=" , "))
