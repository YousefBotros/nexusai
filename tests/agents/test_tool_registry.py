import uuid
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.tools.errors import (
    ToolExecutionError,
    ToolInputError,
    ToolOutputError,
    ToolPermissionDenied,
    UnknownToolError,
)
from nexusai.agents.tools.registry import Risk, ToolContext, ToolRegistry, ToolSpec
from nexusai.core.constants import Permission, RoleName
from nexusai.db.models.audit import AuditLog
from nexusai.db.models.organization import Organization
from nexusai.services.documents import Actor

SECRET = "distinctive-argument-value-7731"


class EchoIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str


class EchoOut(BaseModel):
    text: str


class Spy:
    """Handler double that records calls and either raises, returns a fixed value or echoes."""

    def __init__(self, behaviour: Any = None) -> None:
        self.calls = 0
        self.behaviour = behaviour

    async def __call__(self, ctx: ToolContext, args: EchoIn) -> Any:
        self.calls += 1
        if isinstance(self.behaviour, BaseException):
            raise self.behaviour
        if self.behaviour is not None:
            return self.behaviour
        return EchoOut(text=args.text)


def make_spec(
    handler: Spy,
    *,
    name: str = "echo",
    permission: Permission | None = None,
    input_model: type[BaseModel] = EchoIn,
) -> ToolSpec[Any, Any]:
    return ToolSpec(
        name=name,
        description="Echo the text back.",
        input_model=input_model,
        output_model=EchoOut,
        risk=Risk.READ,
        required_permission=permission,
        handler=handler,
    )


@pytest.fixture
async def ctx(session_factory: async_sessionmaker[AsyncSession]) -> ToolContext:
    async with session_factory() as s:
        org = Organization(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
        s.add(org)
        await s.commit()
        org_id = org.id
    actor = Actor(
        user_id=uuid.uuid4(),
        org_id=org_id,
        department_id=None,
        roles=frozenset({RoleName.EMPLOYEE.value}),
        permissions=frozenset({Permission.CHAT_USE.value}),
    )
    return ToolContext(actor=actor, request_id="req-1", session_factory=session_factory)


async def audit_rows(ctx: ToolContext) -> list[AuditLog]:
    async with ctx.session_factory() as s:
        return list((await s.scalars(select(AuditLog))).all())


def registry_with(spec: ToolSpec[Any, Any]) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(spec)
    return registry


async def test_a_valid_call_returns_the_typed_output_and_writes_one_ok_row(
    ctx: ToolContext,
) -> None:
    registry = registry_with(make_spec(Spy()))

    result = await registry.invoke("echo", {"text": "hi"}, ctx)

    assert result == EchoOut(text="hi")
    (row,) = await audit_rows(ctx)
    assert (row.action, row.resource_type, row.resource_id) == ("tool.call", "tool", "echo")
    assert row.org_id == ctx.actor.org_id
    assert row.actor_user_id == ctx.actor.user_id
    assert row.request_id == "req-1"
    assert row.detail["outcome"] == "ok"
    assert row.detail["risk"] == "read"
    assert isinstance(row.detail["duration_ms"], int)


async def test_an_unknown_tool_is_rejected_and_audited_with_a_truncated_name(
    ctx: ToolContext,
) -> None:
    with pytest.raises(UnknownToolError):
        await ToolRegistry().invoke("x" * 100, {}, ctx)

    (row,) = await audit_rows(ctx)
    assert row.resource_id == "x" * 64
    assert row.detail["outcome"] == "unknown_tool"
    assert row.detail["risk"] is None


@pytest.mark.parametrize("args", [{}, {"text": 5}, {"text": "ok", "org_id": "smuggled"}])
async def test_invalid_or_extra_input_is_rejected_before_the_handler(
    ctx: ToolContext, args: dict[str, object]
) -> None:
    spy = Spy()

    with pytest.raises(ToolInputError):
        await registry_with(make_spec(spy)).invoke("echo", args, ctx)

    assert spy.calls == 0
    (row,) = await audit_rows(ctx)
    assert row.detail["outcome"] == "invalid_input"


async def test_a_missing_permission_is_denied_and_the_handler_never_runs(
    ctx: ToolContext,
) -> None:
    spy = Spy()
    registry = registry_with(make_spec(spy, permission=Permission.USERS_MANAGE))

    with pytest.raises(ToolPermissionDenied):
        await registry.invoke("echo", {"text": "hi"}, ctx)

    assert spy.calls == 0
    (row,) = await audit_rows(ctx)
    assert row.detail["outcome"] == "denied"


async def test_a_held_permission_allows_the_call(ctx: ToolContext) -> None:
    spy = Spy()

    await registry_with(make_spec(spy, permission=Permission.CHAT_USE)).invoke(
        "echo", {"text": "hi"}, ctx
    )

    assert spy.calls == 1


async def test_no_required_permission_means_any_member_is_allowed(ctx: ToolContext) -> None:
    spy = Spy()

    await registry_with(make_spec(spy, permission=None)).invoke("echo", {"text": "hi"}, ctx)

    assert spy.calls == 1


async def test_a_plain_handler_exception_becomes_a_non_recoverable_chained_error(
    ctx: ToolContext,
) -> None:
    boom = ValueError(SECRET)
    registry = registry_with(make_spec(Spy(boom)))

    with pytest.raises(ToolExecutionError) as info:
        await registry.invoke("echo", {"text": "hi"}, ctx)

    assert info.value.recoverable is False
    assert info.value.__cause__ is boom
    assert SECRET not in str(info.value)
    (row,) = await audit_rows(ctx)
    assert row.detail["outcome"] == "error"
    assert SECRET not in repr(row.detail)


async def test_a_handler_raised_tool_error_propagates_unchanged(ctx: ToolContext) -> None:
    original = ToolExecutionError("temporarily unavailable", recoverable=True)
    registry = registry_with(make_spec(Spy(original)))

    with pytest.raises(ToolExecutionError) as info:
        await registry.invoke("echo", {"text": "hi"}, ctx)

    assert info.value is original
    assert info.value.recoverable is True


async def test_a_wrong_output_type_is_rejected_and_audited(ctx: ToolContext) -> None:
    class Other(BaseModel):
        text: str

    registry = registry_with(make_spec(Spy(Other(text="x"))))

    with pytest.raises(ToolOutputError):
        await registry.invoke("echo", {"text": "hi"}, ctx)

    (row,) = await audit_rows(ctx)
    assert row.detail["outcome"] == "invalid_output"


@pytest.mark.parametrize("field", ["org_id", "user_id", "actor", "tenant_id"])
def test_an_input_model_with_an_identity_field_cannot_be_registered(field: str) -> None:
    model = type(
        "Bad",
        (BaseModel,),
        {"model_config": ConfigDict(extra="forbid"), "__annotations__": {field: str}},
    )

    with pytest.raises(ValueError, match="must not declare"):
        ToolRegistry().register(make_spec(Spy(), input_model=model))


def test_an_input_model_that_allows_extra_fields_cannot_be_registered() -> None:
    class Lax(BaseModel):
        text: str

    with pytest.raises(ValueError, match="extra"):
        ToolRegistry().register(make_spec(Spy(), input_model=Lax))


def test_a_duplicate_name_cannot_be_registered() -> None:
    registry = registry_with(make_spec(Spy()))

    with pytest.raises(ValueError, match="already registered"):
        registry.register(make_spec(Spy()))


def test_describe_exposes_the_input_schema_and_risk() -> None:
    described = make_spec(Spy()).describe()

    assert described["name"] == "echo"
    assert described["risk"] == "read"
    assert "text" in described["input_schema"]["properties"]


async def test_audit_detail_never_contains_argument_values(ctx: ToolContext) -> None:
    registry = registry_with(make_spec(Spy()))
    await registry.invoke("echo", {"text": SECRET}, ctx)
    with pytest.raises(ToolInputError):
        await registry.invoke("echo", {"text": SECRET, "extra": 1}, ctx)

    rows = await audit_rows(ctx)
    assert len(rows) == 2
    for row in rows:
        assert SECRET not in repr(row.detail)
        assert set(row.detail) == {"outcome", "risk", "duration_ms"}


async def test_the_audit_row_survives_a_rollback_of_the_callers_session(
    ctx: ToolContext,
) -> None:
    registry = registry_with(make_spec(Spy()))
    caller = ctx.session_factory()
    try:
        caller.add(Organization(name="Scratch", slug="scratch-rolled-back"))
        await registry.invoke("echo", {"text": "hi"}, ctx)
        await caller.rollback()
    finally:
        await caller.close()

    assert len(await audit_rows(ctx)) == 1


async def test_a_failed_audit_write_fails_the_call_and_warns_with_the_tool_name_only(
    ctx: ToolContext, caplog: pytest.LogCaptureFixture
) -> None:
    def broken_factory() -> Any:
        raise RuntimeError("database down")

    broken = ToolContext(actor=ctx.actor, request_id=None, session_factory=broken_factory)
    registry = registry_with(make_spec(Spy()))

    with caplog.at_level("WARNING"), pytest.raises(RuntimeError, match="database down"):
        await registry.invoke("echo", {"text": SECRET}, broken)

    assert any("echo" in r.getMessage() for r in caplog.records)
    assert SECRET not in caplog.text
