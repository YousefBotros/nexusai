"""Error tracking with Sentry (P8-05), only when `SENTRY_DSN` is set.

Without a DSN nothing is initialised and nothing leaves the process. With one, two layers keep
personal data and secrets out:

1. Collection is turned off where the SDK would gather it on its own: user info, cookies, request
   bodies, query strings, model inputs and outputs, database query values, stack-frame local
   variables. Only three harmless request headers are kept.
2. `scrub_event` runs over every event before it is sent. It applies the log redaction (secrets
   and PII patterns) to every string, then adds the P8-01 ids (request, org, user, conversation,
   run) as tags, so an error leads straight to its log lines.

There is no tracing (`traces_sample_rate=0`): latency lives in Prometheus.
"""

from __future__ import annotations

import logging
from typing import Any

import sentry_sdk

from nexusai import __version__
from nexusai.core.config import Settings
from nexusai.core.logging import current_log_context, request_id_ctx, restored_log_context
from nexusai.observability.redaction import redact_text

logger = logging.getLogger(__name__)

PRIVACY: dict[str, Any] = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {
        "request": {"mode": "allowlist", "terms": ["user-agent", "content-type", "x-request-id"]}
    },
    "http_bodies": [],
    "url_query_params": {"mode": "off"},
    "gen_ai": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "stack_frame_variables": False,
}


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def scrub_event(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any]:
    """Redact every string in the event and tag it with the request's ids: those recorded on the
    exception when it left the request, otherwise the ones current now."""
    exc_info = hint.get("exc_info") if hint else None
    exc = exc_info[1] if exc_info else None
    if isinstance(exc, BaseException):
        with restored_log_context(exc):
            return _scrubbed(event)
    return _scrubbed(event)


def _scrubbed(event: dict[str, Any]) -> dict[str, Any]:
    scrubbed: dict[str, Any] = _scrub(event)
    request = scrubbed.get("request")
    if isinstance(request, dict):
        for key in ("data", "cookies", "query_string"):
            request.pop(key, None)
    tags = dict(scrubbed.get("tags") or {})
    request_id = request_id_ctx.get()
    if request_id:
        tags["request_id"] = request_id
    tags.update(current_log_context())
    scrubbed["tags"] = tags
    scrubbed.pop("user", None)  # identity is the user_id tag, never an email or IP
    return scrubbed


def scrub_breadcrumb(crumb: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = _scrub(crumb)
    return result


def init_error_tracking(settings: Settings, *, component: str, transport: Any = None) -> bool:
    """Start Sentry for this process if a DSN is configured. Returns whether it was started.
    `component` (api, worker) becomes a tag and the server name, instead of the host name."""
    if not settings.sentry_dsn:
        return False
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.app_env.value,
        release=settings.sentry_release or f"nexusai@{__version__}",
        server_name=component,
        traces_sample_rate=0.0,
        data_collection=PRIVACY,  # type: ignore[arg-type]
        before_send=scrub_event,  # type: ignore[arg-type]
        before_breadcrumb=scrub_breadcrumb,
        transport=transport,
    )
    sentry_sdk.set_tag("component", component)
    logger.info("error tracking enabled", extra={"component": component})
    return True
