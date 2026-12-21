import json
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.checkpoint import checkpointer_conninfo, open_checkpointer
from nexusai.agents.graph import build_agent_graph
from nexusai.core.config import Environment, Settings
from nexusai.core.constants import RoleName
from nexusai.db.models.audit import AuditLog
from nexusai.db.repositories.agent import ApprovalRepository
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.documents import find_actor
from tests.agents.fakes import make_deps, seed_member, seed_org
from tests.agents.test_agent_runs import SUBMIT_PLAN, WORKFLOW
from tests.conftest import IS_POSTGRES, TEST_DATABASE_URL


def test_the_checkpointer_url_drops_the_sqlalchemy_driver() -> None:
    url = "postgresql+asyncpg://nexus:p%40ss@db:5432/nexusai?sslmode=require"

    assert checkpointer_conninfo(url) == "postgresql://nexus:p%40ss@db:5432/nexusai?sslmode=require"


async def test_outside_tests_a_non_postgres_database_is_refused(settings: Settings) -> None:
    dev = settings.model_copy(update={"app_env": Environment.DEV, "database_url": "sqlite://"})

    with pytest.raises(RuntimeError, match="PostgreSQL"):
        async with open_checkpointer(dev):
            pass


@pytest.mark.skipif(not IS_POSTGRES, reason="needs TEST_DATABASE_URL (Postgres)")
async def test_a_paused_run_resumes_through_a_new_postgres_connection(
    settings: Settings, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    org = await seed_org(session_factory, "acmebank")
    req = await seed_member(session_factory, org, email="req@a.com", department="Finance")
    mgr = await seed_member(session_factory, org, email="admin@a.com", roles=(RoleName.ORG_ADMIN,))
    async with session_factory() as s:
        requester = await find_actor(s, org_id=org, user_id=req.user_id)
        approver = await find_actor(s, org_id=org, user_id=mgr.user_id)
    assert requester is not None and approver is not None

    async with open_checkpointer(settings) as saver:
        graph = build_agent_graph(
            make_deps(session_factory, [WORKFLOW, SUBMIT_PLAN]), checkpointer=saver
        )
        run = await AgentRunService(graph, session_factory).start(requester, "submit my hotel")
    assert run.status == "awaiting_approval"
    async with session_factory() as s:
        (approval,) = await ApprovalRepository(s, org).for_run(run.id)

    # Nothing from the first saver or graph survives: only Postgres carries the paused state.
    async with open_checkpointer(settings) as saver:
        graph = build_agent_graph(make_deps(session_factory, []), checkpointer=saver)
        done = await AgentRunService(graph, session_factory).decide(
            approver, approval.id, approve=True, reason=None
        )

    assert done.status == "completed"
    assert json.loads(json.dumps(done.citations)) == []


def _worker(*args: str) -> dict[str, str]:
    repo_root = Path(__file__).resolve().parents[2]
    done = subprocess.run(
        [sys.executable, "-m", "tests.agents.resume_worker", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    result: dict[str, str] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


@pytest.mark.skipif(not IS_POSTGRES, reason="needs TEST_DATABASE_URL (Postgres)")
async def test_a_run_paused_in_one_process_is_approved_and_finished_in_another(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org = await seed_org(session_factory, "acmebank")
    req = await seed_member(session_factory, org, email="req@a.com", department="Finance")
    admin = await seed_member(
        session_factory, org, email="admin@a.com", roles=(RoleName.ORG_ADMIN,)
    )

    paused = _worker("start", TEST_DATABASE_URL, str(org), str(req.user_id))
    finished = _worker(
        "decide", TEST_DATABASE_URL, str(org), str(admin.user_id), paused["approval_id"]
    )

    assert paused["status"] == "awaiting_approval"
    assert finished["status"] == "completed"
    async with session_factory() as s:
        rows = await s.scalars(select(AuditLog).where(AuditLog.action == "tool.call"))
        calls = sorted(r.resource_id for r in rows.all())
    # The step finished before the pause is not re-run after the restart.
    assert calls == ["create_reimbursement_request", "get_employee_profile"]
