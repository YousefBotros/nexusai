"""Client for the ERP that receives approved reimbursements (P6-05).

Errors are split by what the caller may do next:
- `ErpUnavailable`: a timeout, a connection failure or a 5xx. The request may or may not have
  been stored, so the caller retries **with the same idempotency key**; the ERP then returns the
  record it already has instead of creating a second one.
- `ErpRejected`: a 4xx. Retrying will not help (bad key, invalid body, idempotency conflict).

Messages carry status codes and error codes only, never request or response bodies.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

import httpx

from nexusai.resilience import CircuitOpenError, RetryPolicy, acall, breaker


class ErpError(RuntimeError):
    retryable = False


class ErpUnavailable(ErpError):
    retryable = True

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after  # set when the circuit is open: wait at least this long


class ErpRejected(ErpError):
    pass


@dataclass(frozen=True)
class ErpSubmission:
    external_ref: str
    employee_ref: str
    cost_center: str | None
    category: str
    amount: Decimal
    currency: str
    expense_date: date
    description: str

    def to_json(self) -> dict[str, Any]:
        return {
            "external_ref": self.external_ref,
            "employee_ref": self.employee_ref,
            "cost_center": self.cost_center,
            "category": self.category,
            "amount": f"{self.amount:.2f}",
            "currency": self.currency,
            "expense_date": self.expense_date.isoformat(),
            "description": self.description,
        }


@dataclass(frozen=True)
class ErpRecord:
    erp_id: str
    status: str
    replayed: bool  # True when the ERP returned a record it already had for this key


class ErpClient(Protocol):
    async def create_reimbursement(
        self, submission: ErpSubmission, *, idempotency_key: str
    ) -> ErpRecord: ...


class HttpErpClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout_s: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout_s
        self._transport = transport

    async def create_reimbursement(
        self, submission: ErpSubmission, *, idempotency_key: str
    ) -> ErpRecord:
        """Behind the `erp` circuit breaker (P9-01), with one attempt per call: the workflow's
        durable retry (`submission_retrying`, counted in Postgres) is the retry layer, and a
        second layer here would only multiply failures. While the circuit is open the call fails
        at once and says how long to wait, so the workflow does not spend its attempts."""
        try:
            return await acall(
                lambda: self._post(submission, idempotency_key),
                breaker=breaker("erp"),
                policy=RetryPolicy(attempts=1),
            )
        except CircuitOpenError as exc:
            raise ErpUnavailable("circuit_open", retry_after=exc.retry_after) from exc

    async def _post(self, submission: ErpSubmission, idempotency_key: str) -> ErpRecord:
        headers = {"X-API-Key": self._api_key, "Idempotency-Key": idempotency_key}
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url, timeout=self._timeout, transport=self._transport
            ) as client:
                resp = await client.post(
                    "/reimbursements", json=submission.to_json(), headers=headers
                )
        except httpx.TransportError as exc:  # timeouts and connection failures
            raise ErpUnavailable(type(exc).__name__) from exc
        if resp.status_code >= 500 or resp.status_code == 429:
            raise ErpUnavailable(f"http_{resp.status_code}")
        if resp.status_code >= 400:
            raise ErpRejected(f"http_{resp.status_code}:{_error_code(resp)}")
        try:
            body = resp.json()
            return ErpRecord(
                erp_id=str(body["id"]),
                status=str(body["status"]),
                replayed=resp.headers.get("Idempotent-Replayed") == "true",
            )
        except (ValueError, KeyError, TypeError) as exc:
            # The ERP may have stored it; same handling as a lost reply.
            raise ErpUnavailable("malformed_response") from exc


def _error_code(resp: httpx.Response) -> str:
    try:
        return str(resp.json()["error"]["code"])[:50]
    except (ValueError, KeyError, TypeError):
        return "unknown"
