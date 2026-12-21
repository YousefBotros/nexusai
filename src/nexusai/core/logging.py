"""Structured JSON logging with a per-request correlation id and context (P8-01).

Every line carries `request_id`, `org_id`, `user_id`, `conversation_id` and `run_id` (null when not
known yet), so one chat request can be followed through the logs. The ids are bound where they
become known (`bind_log_context`) and live in a context variable, so concurrent requests never see
each other's ids. Every line also passes the redaction filter (`nexusai.observability.redaction`).
"""

import json
import logging
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

from nexusai.observability.redaction import RedactionFilter

request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)

LOG_CONTEXT_KEYS = ("org_id", "user_id", "conversation_id", "run_id")
_EMPTY: Mapping[str, str] = MappingProxyType({})
_log_context: ContextVar[Mapping[str, str]] = ContextVar("log_context", default=_EMPTY)


def bind_log_context(**ids: object) -> None:
    """Add ids to the current context; None values are ignored. Unknown keys are refused, so a
    caller cannot put free text (and with it, content) on every line."""
    unknown = set(ids) - set(LOG_CONTEXT_KEYS)
    if unknown:
        raise ValueError(f"not a log context key: {sorted(unknown)}")
    merged = dict(_log_context.get())
    merged.update({k: str(v) for k, v in ids.items() if v is not None})
    _log_context.set(MappingProxyType(merged))


def current_log_context() -> Mapping[str, str]:
    return _log_context.get()


@contextmanager
def log_context(**ids: object) -> Iterator[None]:
    """Bind ids for a block and restore the previous context after it. For work that is not a
    request (a worker task, one run among several in a sweep), where nothing else resets it."""
    token = _log_context.set(_log_context.get())
    try:
        bind_log_context(**ids)
        yield
    finally:
        _log_context.reset(token)


_EXC_ATTR = "__nexusai_log_context__"


def attach_log_context(exc: BaseException) -> None:
    """Record the current ids on an exception leaving a request. Starlette handles unhandled
    errors in its outermost middleware, after the request context has been cleared, so the
    error log line and the Sentry event read the ids from the exception instead."""
    if not hasattr(exc, _EXC_ATTR):
        setattr(exc, _EXC_ATTR, (request_id_ctx.get(), _log_context.get()))


@contextmanager
def restored_log_context(exc: BaseException) -> Iterator[None]:
    """Re-enter the ids recorded by `attach_log_context`, if any, for the block."""
    saved = getattr(exc, _EXC_ATTR, None)
    if saved is None:
        yield
        return
    request_token = request_id_ctx.set(saved[0])
    context_token = _log_context.set(saved[1])
    try:
        yield
    finally:
        _log_context.reset(context_token)
        request_id_ctx.reset(request_token)


def reset_log_context() -> object:
    """Start a request with no ids; returns the token for `restore_log_context`."""
    return _log_context.set(_EMPTY)


def restore_log_context(token: object) -> None:
    _log_context.reset(token)  # type: ignore[arg-type]


_STANDARD_ATTRS = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "taskName",
}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": request_id_ctx.get(),
        }
        context = _log_context.get()
        for key in LOG_CONTEXT_KEYS:
            payload[key] = context.get(key)
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS and not key.startswith("_"):
                payload[key] = value
        if record.exc_text:  # set, and redacted, by RedactionFilter
            payload["exception"] = record.exc_text
        elif record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


class _TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        rid = request_id_ctx.get() or "-"
        ids = " ".join(f"{k}={v}" for k, v in _log_context.get().items())
        head = f"{self.formatTime(record)} {record.levelname:<7} [{rid}{' ' + ids if ids else ''}]"
        head = f"{head} {record.name}"
        return f"{head}: {record.getMessage()}"


def configure_logging(level: str = "INFO", *, json_logs: bool = True) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if json_logs else _TextFormatter())
    handler.addFilter(RedactionFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    # We emit our own request log line; silence uvicorn's duplicate access log.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").handlers.clear()
