"""Mock ERP: create, read and cancel reimbursements behind an API key.

It behaves the way NexusAI must expect a real ERP to behave:

- **Idempotency keys.** Every create carries an `Idempotency-Key`. Repeating a key with the same
  body returns the original record instead of creating a second one; repeating it with a different
  body is a 409. This is what lets the caller retry a submission without paying twice.
- **Configurable latency and failures.** Two kinds of failure, because they need different
  handling by the caller:
  - `failure_rate`: the request fails *before* anything is stored (a clean 503);
  - `lost_response_rate`: the record *is* stored, then the reply is lost (also a 503). A caller
    that retries with a new key here would create a duplicate.
  `fail_next` forces the next N creates to fail cleanly, for deterministic tests.

State is in memory; restarting the process forgets everything. Records are scoped by API key, so
two clients never see each other's reimbursements or idempotency keys.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import random
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

Status = Literal["received", "cancelled"]


class ErpSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MOCK_ERP_", env_file=".env", extra="ignore")

    # Comma-separated. Each key is one client; records and idempotency keys are scoped by key.
    api_keys: str = "dev-erp-key"
    latency_ms: int = Field(default=0, ge=0, le=60_000)
    failure_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    lost_response_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    seed: int | None = None


@dataclass
class Behaviour:
    """Mutable at runtime (tests and the /_control endpoint change it)."""

    latency_ms: int = 0
    failure_rate: float = 0.0
    lost_response_rate: float = 0.0
    fail_next: int = 0
    lose_next: int = 0


class ReimbursementIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_ref: str = Field(min_length=1, max_length=100)  # the caller's own request id
    employee_ref: str = Field(min_length=1, max_length=100)
    cost_center: str | None = Field(default=None, max_length=100)
    category: str = Field(min_length=1, max_length=100)
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    expense_date: date
    description: str = Field(min_length=1, max_length=1000)


class Reimbursement(ReimbursementIn):
    id: str
    status: Status
    created_at: datetime
    cancelled_at: datetime | None = None


@dataclass
class _Client:
    records: dict[str, Reimbursement] = field(default_factory=dict)
    # idempotency key -> (fingerprint of the body, record id)
    keys: dict[str, tuple[str, str]] = field(default_factory=dict)


class Store:
    def __init__(self) -> None:
        self.clients: dict[str, _Client] = {}
        self.lock = asyncio.Lock()

    def client(self, key_id: str) -> _Client:
        return self.clients.setdefault(key_id, _Client())


def _error(code: int, error: str, message: str) -> HTTPException:
    return HTTPException(status_code=code, detail={"code": error, "message": message})


def _fingerprint(body: ReimbursementIn) -> str:
    canonical = json.dumps(body.model_dump(mode="json"), sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def client_id(request: Request, x_api_key: Annotated[str | None, Header()] = None) -> str:
    """The caller's key, checked in constant time; state is keyed by a hash, never the key."""
    given = (x_api_key or "").encode()
    keys: frozenset[str] = request.app.state.api_keys
    if not any(hmac.compare_digest(given, k.encode()) for k in keys):
        raise _error(401, "unauthorized", "Missing or invalid API key.")
    return hashlib.sha256(given).hexdigest()[:16]


ClientId = Annotated[str, Depends(client_id)]


class ControlIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    latency_ms: int | None = Field(default=None, ge=0, le=60_000)
    failure_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    lost_response_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    fail_next: int | None = Field(default=None, ge=0)
    lose_next: int | None = Field(default=None, ge=0)


def create_app(settings: ErpSettings | None = None) -> FastAPI:
    settings = settings or ErpSettings()
    keys = {k.strip() for k in settings.api_keys.split(",") if k.strip()}
    if not keys:
        raise ValueError("MOCK_ERP_API_KEYS must name at least one key")
    app = FastAPI(title="Mock ERP", version="1.0")
    app.state.behaviour = Behaviour(
        latency_ms=settings.latency_ms,
        failure_rate=settings.failure_rate,
        lost_response_rate=settings.lost_response_rate,
    )
    app.state.store = Store()
    app.state.api_keys = frozenset(keys)
    app.state.random = random.Random(settings.seed)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException) -> JSONResponse:
        detail = (
            exc.detail
            if isinstance(exc.detail, dict)
            else {"code": "error", "message": str(exc.detail)}
        )
        return JSONResponse({"error": detail}, status_code=exc.status_code, headers=exc.headers)

    async def _delay() -> None:
        ms = app.state.behaviour.latency_ms
        if ms:
            await asyncio.sleep(ms / 1000)

    def _roll(rate: float) -> bool:
        return rate > 0 and app.state.random.random() < rate

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/reimbursements", status_code=status.HTTP_201_CREATED)
    async def create(
        body: ReimbursementIn,
        client: ClientId,
        idempotency_key: Annotated[str | None, Header(max_length=200)] = None,
    ) -> JSONResponse:
        if not idempotency_key:
            raise _error(400, "idempotency_key_required", "Send an Idempotency-Key header.")
        await _delay()
        behaviour: Behaviour = app.state.behaviour
        if behaviour.fail_next > 0 or _roll(behaviour.failure_rate):
            behaviour.fail_next = max(0, behaviour.fail_next - 1)
            raise _error(503, "unavailable", "The ERP is temporarily unavailable.")
        store: Store = app.state.store
        fingerprint = _fingerprint(body)
        async with store.lock:
            state = store.client(client)
            seen = state.keys.get(idempotency_key)
            if seen is not None:
                if seen[0] != fingerprint:
                    raise _error(
                        409,
                        "idempotency_conflict",
                        "This Idempotency-Key was used with a different request.",
                    )
                record = state.records[seen[1]]
                return JSONResponse(
                    record.model_dump(mode="json"),
                    status_code=200,
                    headers={"Idempotent-Replayed": "true"},
                )
            record = Reimbursement(
                **body.model_dump(),
                id=f"ERP-{uuid.uuid4().hex[:12].upper()}",
                status="received",
                created_at=datetime.now(UTC),
            )
            state.records[record.id] = record
            state.keys[idempotency_key] = (fingerprint, record.id)
        if behaviour.lose_next > 0 or _roll(behaviour.lost_response_rate):
            behaviour.lose_next = max(0, behaviour.lose_next - 1)
            raise _error(503, "unavailable", "The ERP is temporarily unavailable.")
        return JSONResponse(record.model_dump(mode="json"), status_code=201)

    def _find(client: str, record_id: str) -> Reimbursement:
        record = app.state.store.client(client).records.get(record_id)
        if record is None:
            raise _error(404, "not_found", "No such reimbursement.")
        return record  # type: ignore[no-any-return]

    @app.get("/reimbursements/{record_id}")
    async def get(record_id: str, client: ClientId) -> Reimbursement:
        await _delay()
        return _find(client, record_id)

    @app.get("/reimbursements")
    async def find_by_ref(external_ref: str, client: ClientId) -> list[Reimbursement]:
        """Lets a caller that lost a reply check whether its request was stored."""
        records = app.state.store.client(client).records.values()
        return [r for r in records if r.external_ref == external_ref]

    @app.post("/reimbursements/{record_id}/cancel")
    async def cancel(record_id: str, client: ClientId) -> Reimbursement:
        await _delay()
        async with app.state.store.lock:
            record = _find(client, record_id)
            if record.status != "cancelled":
                record.status = "cancelled"
                record.cancelled_at = datetime.now(UTC)
        return record

    @app.post("/_control")
    async def control(body: ControlIn, client: ClientId) -> dict[str, Any]:
        """Change failure behaviour at runtime, for demos and end-to-end tests."""
        behaviour: Behaviour = app.state.behaviour
        for name, value in body.model_dump(exclude_none=True).items():
            setattr(behaviour, name, value)
        return behaviour.__dict__.copy()

    return app
