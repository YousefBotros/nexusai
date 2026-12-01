import json
import logging

from nexusai.core.logging import JsonFormatter, request_id_ctx


def _record(msg: str, **extra: object) -> logging.LogRecord:
    rec = logging.LogRecord("t", logging.INFO, __file__, 1, msg, (), None)
    rec.__dict__.update(extra)
    return rec


def test_json_log_has_request_id_and_extras() -> None:
    token = request_id_ctx.set("req-123")
    try:
        out = json.loads(JsonFormatter().format(_record("hello", path="/x")))
    finally:
        request_id_ctx.reset(token)
    assert out["message"] == "hello"
    assert out["request_id"] == "req-123"
    assert out["path"] == "/x"
    assert out["level"] == "INFO"


def test_json_log_without_request_context() -> None:
    assert json.loads(JsonFormatter().format(_record("x")))["request_id"] is None
