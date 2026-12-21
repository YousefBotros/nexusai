"""One half of the cross-process resume test (P4-09), run in a fresh interpreter.

    python -m tests.agents.resume_worker start  <database_url> <org_id> <user_id>
    python -m tests.agents.resume_worker decide <database_url> <org_id> <user_id> <approval_id>

Prints one JSON line. Nothing is shared with the parent process except Postgres.
"""

import asyncio
import json
import sys
import uuid

from nexusai.agents.checkpoint import open_checkpointer
from nexusai.agents.graph import build_agent_graph
from nexusai.core.config import Environment, Settings
from nexusai.db.repositories.agent import ApprovalRepository
from nexusai.db.session import create_engine, create_session_factory
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.documents import find_actor
from tests.agents.fakes import make_deps
from tests.agents.test_agent_runs import SUBMIT_PLAN, WORKFLOW


async def main(command: str, url: str, org_id: str, user_id: str, approval_id: str = "") -> None:
    settings = Settings(
        _env_file=None,
        app_env=Environment.TEST,
        database_url=url,
        jwt_secret_key="resume-worker-secret-0123456789-0123456789",
    )
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    try:
        async with factory() as s:
            actor = await find_actor(s, org_id=uuid.UUID(org_id), user_id=uuid.UUID(user_id))
        assert actor is not None
        script: list[str | BaseException] = [WORKFLOW, SUBMIT_PLAN] if command == "start" else []
        async with open_checkpointer(settings) as saver:
            graph = build_agent_graph(make_deps(factory, script), checkpointer=saver)
            service = AgentRunService(graph, factory)
            if command == "start":
                run = await service.start(actor, "submit my hotel expense")
                async with factory() as s:
                    (approval,) = await ApprovalRepository(s, actor.org_id).for_run(run.id)
                result = {"status": run.status, "approval_id": str(approval.id)}
            else:
                run = await service.decide(actor, uuid.UUID(approval_id), approve=True, reason=None)
                result = {"status": run.status}
        print(json.dumps(result))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
