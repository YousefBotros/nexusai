"""Redact secrets and PII from every log record before it is written (P8-01).

The rule is that code logs ids, types and counts, never payloads (CLAUDE.md). This filter is the
net under that rule, for the line that breaks it: an exception message that quotes a connection
URL, a provider error that echoes a key, an email address in a validation error. It rewrites the
message, string extras and the formatted traceback; it never drops a record.

Secrets are matched by shape (tokens, keys, credentials in URLs, `password=...` pairs). PII uses
the guardrail patterns (`security.guardrails.pii`), which were calibrated so that UUIDs,
timestamps and counts are left alone.
"""

from __future__ import annotations

import logging
import re

from nexusai.security.guardrails.pii import redact as redact_pii

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # A user:password pair in a URL (database, Redis, broker): keep the user, drop the password.
    (re.compile(r"(?P<head>\b[a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s@/]+(?=@)"), r"\g<head>[REDACTED]"),
    (re.compile(r"\beyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]{5,}"), "[REDACTED:jwt]"),
    (re.compile(r"(?i)\b(bearer)\s+[\w.~+/-]{8,}=*"), r"\1 [REDACTED]"),
    (re.compile(r"\bAIza[\w-]{30,}"), "[REDACTED:api_key]"),
    (re.compile(r"\bjina_[A-Za-z0-9]{16,}"), "[REDACTED:api_key]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED:api_key]"),
    (
        re.compile(
            r"(?i)(?P<name>\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|"
            r"refresh[_-]?token|token|authorization|dsn)\b"
            # `name=value`, `"name": "value"` or `name:value`, not prose like "token: expired".
            r"(?:\s*=\s*[\"']?|[\"']?\s*:\s*[\"']|:(?=\S)))"
            r"(?P<value>[^\s\"',;&]+)"
        ),
        r"\g<name>[REDACTED]",
    ),
]


def redact_text(text: str) -> str:
    """Secrets first (a key can contain digits the PII patterns would misread), then PII."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return redact_pii(text).text


class RedactionFilter(logging.Filter):
    """Attached to the log handler, so it covers third-party loggers too."""

    def __init__(self, standard_attrs: frozenset[str] | None = None) -> None:
        super().__init__()
        self._standard = standard_attrs or _STANDARD_ATTRS

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a broken format string must not lose the line
            message = str(record.msg)
        record.msg, record.args = redact_text(message), None
        for key, value in list(record.__dict__.items()):
            if key not in self._standard and not key.startswith("_") and isinstance(value, str):
                setattr(record, key, redact_text(value))
        if record.exc_info and record.exc_info[0] is not None:
            # Format the traceback now: formatters write `exc_text` when it is set, so the redacted
            # text is what reaches the output. `exc_info` stays for handlers that need the
            # exception object itself.
            record.exc_text = redact_text(logging.Formatter().formatException(record.exc_info))
        elif record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        return True


_STANDARD_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "taskName",
}
