import asyncio
import json
import logging

import pytest

from nexusai.core.logging import (
    JsonFormatter,
    bind_log_context,
    current_log_context,
    log_context,
    request_id_ctx,
)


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


def test_bound_ids_are_on_the_line_and_unbound_ones_are_null() -> None:
    with log_context():
        bind_log_context(org_id="org-1", user_id=None)
        out = json.loads(JsonFormatter().format(_record("x")))
    assert (out["org_id"], out["user_id"], out["run_id"]) == ("org-1", None, None)


def test_a_scoped_context_is_restored_after_the_block() -> None:
    with log_context(org_id="outer"):
        with log_context(run_id="run-1"):
            assert dict(current_log_context()) == {"org_id": "outer", "run_id": "run-1"}
        assert dict(current_log_context()) == {"org_id": "outer"}


def test_only_known_ids_can_be_bound() -> None:
    with pytest.raises(ValueError, match="question"):
        bind_log_context(question="what is my salary?")


async def test_concurrent_tasks_keep_their_own_ids() -> None:
    async def work(org: str) -> str | None:
        bind_log_context(org_id=org)
        await asyncio.sleep(0)
        return current_log_context().get("org_id")

    assert await asyncio.gather(work("a"), work("b")) == ["a", "b"]
