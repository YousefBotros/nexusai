import logging
import re
import time
import uuid
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from nexusai.core.constants import API_V1_PREFIX
from nexusai.core.logging import (
    attach_log_context,
    request_id_ctx,
    reset_log_context,
    restore_log_context,
)
from nexusai.observability.metrics import observe_request
from nexusai.observability.usage import UsageEvent, totals, usage_ledger

logger = logging.getLogger("nexusai.request")
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
REQUEST_ID_HEADER = "X-Request-ID"


class RequestContextMiddleware:
    """Assigns a request id (honoring a sane inbound one), echoes it in the response
    and emits one structured log line per request. Pure ASGI so contextvars behave."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get(REQUEST_ID_HEADER)
        request_id = (
            incoming if incoming and _VALID_REQUEST_ID.match(incoming) else uuid.uuid4().hex
        )
        token = request_id_ctx.set(request_id)
        context_token = reset_log_context()  # ids are bound later, once known (P8-01)
        scope.setdefault("state", {})["request_id"] = request_id
        status = 500
        started = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        factory = getattr(getattr(scope.get("app"), "state", None), "session_factory", None)
        try:
            # Provider calls made while serving the request are stored with their cost (P8-02)
            # when the ledger closes, after the request line below.
            async with usage_ledger(factory) as usage:
                try:
                    await self.app(scope, receive, send_wrapper)
                except BaseException as exc:
                    attach_log_context(exc)  # for the 500 handler and Sentry, which run outside
                    raise
                finally:
                    observe_request(
                        scope["method"],
                        route_template(scope),
                        status,
                        time.perf_counter() - started,
                    )
                    logger.info(
                        "request",
                        extra={
                            "method": scope["method"],
                            "path": scope["path"],
                            "status": status,
                            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                            **_usage_fields(usage),
                        },
                    )
        finally:
            restore_log_context(context_token)
            request_id_ctx.reset(token)


def route_template(scope: Scope) -> str:
    """The matched route's template (`/api/v1/conversations/{conversation_id}`), never the raw
    path, which would make one metric series per id. FastAPI gives the route's path without the
    prefix the API router is included under, so that one known prefix is added back."""
    path = getattr(scope.get("route"), "path", None)
    if path is None:
        return "unmatched"
    if scope["path"].startswith(f"{API_V1_PREFIX}/") and not path.startswith(API_V1_PREFIX):
        return f"{API_V1_PREFIX}{path}"
    return str(path)


def _usage_fields(events: list[UsageEvent]) -> dict[str, Any]:
    """Provider calls, tokens and cost of this request, on its log line; nothing if none."""
    if not events:
        return {}
    total = totals(events)
    return {
        "provider_calls": total.calls,
        "input_tokens": total.input_tokens,
        "output_tokens": total.output_tokens,
        "cost_usd": str(total.cost_usd) if total.cost_usd is not None else None,
    }
