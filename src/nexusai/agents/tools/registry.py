"""The single entry point for agent tool calls (ADR-0010 decision 5).

Order inside `invoke` is fixed: resolve -> validate input -> check permission -> run -> validate
output. Identity comes only from `ToolContext`; tool inputs can never carry it. Every call writes
one audit row in its own transaction, so the record survives a rollback of the caller's work.
"""

import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.tools.errors import (
    ToolError,
    ToolExecutionError,
    ToolInputError,
    ToolOutputError,
    ToolPermissionDenied,
    UnknownToolError,
)
from nexusai.core.constants import Permission
from nexusai.db.models.audit import AuditLog
from nexusai.services.documents import Actor

logger = logging.getLogger(__name__)

In = TypeVar("In", bound=BaseModel)
Out = TypeVar("Out", bound=BaseModel)

FORBIDDEN_INPUT_FIELDS = frozenset({"org_id", "user_id", "actor", "tenant_id"})
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_RESOURCE_ID_MAX = 64  # audit_logs.resource_id column width
# Outcomes that imply the handler already ran (so a failed audit write must not hide it).
_HANDLER_RAN = frozenset({"ok", "error", "invalid_output"})


class Risk(StrEnum):
    READ = "read"
    WRITE = "write"
    SENSITIVE = "sensitive"


@dataclass(frozen=True)
class ToolContext:
    """The only source of identity for a tool. `actor.roles` must come from Postgres
    (`load_actor`), never from token claims or model output."""

    actor: Actor
    request_id: str | None
    session_factory: async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class ToolSpec(Generic[In, Out]):
    name: str
    description: str
    input_model: type[In]
    output_model: type[Out]
    risk: Risk
    # None: any active member of the organization may call it.
    required_permission: Permission | None
    handler: Callable[[ToolContext, In], Awaitable[Out]]

    def describe(self) -> dict[str, Any]:
        """What the planner prompt may show: never the handler or the role names."""
        return {
            "name": self.name,
            "description": self.description,
            "risk": self.risk.value,
            "input_schema": self.input_model.model_json_schema(),
        }


def _validate_spec(spec: ToolSpec[Any, Any]) -> None:
    if not _NAME_RE.match(spec.name):
        raise ValueError("tool name must be snake_case and at most 64 characters")
    banned = FORBIDDEN_INPUT_FIELDS & set(spec.input_model.model_fields)
    if banned:
        raise ValueError(f"tool {spec.name!r} input must not declare {sorted(banned)}")
    if spec.input_model.model_config.get("extra") != "forbid":
        # Unknown fields must fail loudly, not be dropped or smuggled through.
        raise ValueError(f"tool {spec.name!r} input model must set extra='forbid'")


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec[Any, Any]] = {}

    def register(self, spec: ToolSpec[Any, Any]) -> None:
        _validate_spec(spec)
        if spec.name in self._tools:
            raise ValueError(f"tool {spec.name!r} is already registered")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec[Any, Any]:
        spec = self._tools.get(name)
        if spec is None:
            raise UnknownToolError("unknown tool")
        return spec

    def specs(self) -> list[ToolSpec[Any, Any]]:
        return list(self._tools.values())

    async def invoke(
        self, name: str, raw_args: Mapping[str, object], ctx: ToolContext
    ) -> BaseModel:
        started = time.perf_counter()
        spec = self._tools.get(name)
        result: BaseModel | None = None
        failure: ToolError | None = None
        outcome = "ok"
        try:
            result = await _run(spec, raw_args, ctx)
        except ToolError as exc:
            failure = exc
            outcome = _outcome_for(exc)
        duration_ms = int((time.perf_counter() - started) * 1000)
        try:
            await _write_audit(ctx, name, spec, outcome, duration_ms)
        except Exception:
            if outcome in _HANDLER_RAN:
                logger.warning("tool ran but its audit row was not written: %s", name[:64])
            raise
        if failure is not None:
            raise failure
        assert result is not None
        return result


async def _run(
    spec: ToolSpec[Any, Any] | None, raw_args: Mapping[str, object], ctx: ToolContext
) -> BaseModel:
    if spec is None:
        raise UnknownToolError("unknown tool")
    try:
        args = spec.input_model.model_validate(dict(raw_args))
    except ValidationError:
        # `from None`: pydantic errors embed the offending input values.
        raise ToolInputError(f"invalid input for tool {spec.name!r}") from None
    _check_permission(spec, ctx.actor)
    try:
        result: BaseModel = await spec.handler(ctx, args)
    except ToolError:
        raise
    except Exception as exc:
        raise ToolExecutionError(f"tool {spec.name!r} failed", recoverable=False) from exc
    if not isinstance(result, spec.output_model):
        raise ToolOutputError(f"tool {spec.name!r} returned an invalid output")
    checked: BaseModel = result
    return checked


def _check_permission(spec: ToolSpec[Any, Any], actor: Actor) -> None:
    if spec.required_permission is None:
        return
    if not actor.can(spec.required_permission.value):
        raise ToolPermissionDenied(f"not permitted to call tool {spec.name!r}")


def _outcome_for(exc: ToolError) -> str:
    if isinstance(exc, UnknownToolError):
        return "unknown_tool"
    if isinstance(exc, ToolInputError):
        return "invalid_input"
    if isinstance(exc, ToolPermissionDenied):
        return "denied"
    if isinstance(exc, ToolOutputError):
        return "invalid_output"
    return "error"


async def _write_audit(
    ctx: ToolContext,
    name: str,
    spec: ToolSpec[Any, Any] | None,
    outcome: str,
    duration_ms: int,
) -> None:
    """Own transaction: committed even if the caller's session is later rolled back. The detail
    holds no argument values, outputs or error text."""
    row = AuditLog(
        org_id=ctx.actor.org_id,
        actor_user_id=ctx.actor.user_id,
        action="tool.call",
        resource_type="tool",
        resource_id=name[:_RESOURCE_ID_MAX],
        detail={
            "outcome": outcome,
            "risk": spec.risk.value if spec is not None else None,
            "duration_ms": duration_ms,
        },
        request_id=ctx.request_id,
    )
    async with ctx.session_factory() as session:
        session.add(row)
        await session.commit()
