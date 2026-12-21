"""EXPLAIN ANALYZE the hot queries (P9-05) on a scratch database seeded at realistic volume.

The statements are the application's own: the script calls the real functions and records the SQL
they send, then explains each one with its parameters. A hand-copied query would drift from the
code; these cannot. Findings are written up in docs/reports/query-plans.md.

    createdb nexusai_explain && DATABASE_URL=postgresql+asyncpg://.../nexusai_explain \\
        alembic upgrade head
    DATABASE_URL=postgresql+asyncpg://.../nexusai_explain python scripts/explain_hot_queries.py

It refuses a database that already has an organization: it is for scratch databases only.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.config import Settings
from nexusai.core.pagination import PageParams
from nexusai.db.repositories.audit import AuditLogRepository
from nexusai.db.repositories.conversation import ConversationRepository, MessageRepository
from nexusai.db.repositories.usage import UsageRepository
from nexusai.db.session import create_engine, create_session_factory
from nexusai.ingestion.runner import dispatch_pending_jobs
from nexusai.rag.scope import resolve_scope
from nexusai.services.failed_tasks import list_failed_tasks

ORGS = 5  # one is measured; the others make the org filter do real work
PER_ORG = {
    "departments": 10,
    "users": 2_000,
    "documents": 5_000,
    "conversations": 2_000,
    "messages_per_conversation": 20,
    "audit_logs": 50_000,
    "llm_usage": 20_000,
    "failed_tasks": 50,
}

# One statement per organization; :org is bound. Distributions roughly match a real tenant:
# most documents open to all employees, a quarter restricted with grants, a few held for review.
SEED = [
    """INSERT INTO departments (id, org_id, name)
       SELECT gen_random_uuid(), :org, 'Dept ' || i FROM generate_series(1, :departments) i""",
    """INSERT INTO users (id, org_id, email, full_name, password_hash, is_active, department_id)
       SELECT gen_random_uuid(), :org, 'u' || i || '-' || :tag || '@example.test', 'User ' || i,
              'x', true,
              (SELECT id FROM departments WHERE org_id = :org ORDER BY name
               OFFSET (i % :departments) LIMIT 1)
       FROM generate_series(1, :users) i""",
    """INSERT INTO user_roles (user_id, role_id, org_id)
       SELECT u.id, r.id, :org FROM users u
       JOIN roles r ON r.name = 'employee' WHERE u.org_id = :org""",
    """INSERT INTO user_roles (user_id, role_id, org_id)
       SELECT u.id, r.id, :org FROM users u JOIN roles r ON r.name = 'manager'
       WHERE u.org_id = :org AND abs(hashtext(u.id::text)) % 20 = 0""",
    """INSERT INTO documents (id, org_id, department_id, external_id, title, document_type,
                              classification, access_level, lifecycle_status, manifest_snapshot,
                              unresolved_supersession_refs)
       SELECT gen_random_uuid(), :org,
              (SELECT id FROM departments WHERE org_id = :org ORDER BY name
               OFFSET (i % :departments) LIMIT 1),
              'D-' || i, 'Document ' || i, 'policy', 'INTERNAL',
              CASE WHEN i % 20 < 12 THEN 'ALL_EMPLOYEES' WHEN i % 20 < 17 THEN 'ROLE_RESTRICTED'
                   WHEN i % 20 < 19 THEN 'NAMED_RESTRICTED' ELSE 'NEEDS_REVIEW' END,
              CASE WHEN i % 20 < 17 THEN 'CURRENT' WHEN i % 20 < 19 THEN 'SUPERSEDED'
                   ELSE 'DRAFT' END,
              '{}', '[]'
       FROM generate_series(1, :documents) i""",
    """INSERT INTO document_versions (id, org_id, document_id, version_number, ingestion_status,
                                      is_current, filename, file_type, size_bytes,
                                      content_sha256, security_flags, injection_patterns_matched)
       SELECT gen_random_uuid(), :org, d.id, 1, 'READY', true, 'f.pdf', 'PDF', 1,
              md5(d.id::text) || md5(d.id::text || 'x'), '[]', '[]'
       FROM documents d WHERE d.org_id = :org""",
    """INSERT INTO ingestion_jobs (id, org_id, document_version_id, status, attempts, max_attempts)
       SELECT gen_random_uuid(), :org, v.id,
              CASE WHEN abs(hashtext(v.id::text)) % 100 = 0 THEN 'FAILED' ELSE 'SUCCEEDED' END,
              1, 5
       FROM document_versions v WHERE v.org_id = :org""",
    # Restricted documents: a department-scoped role grant, a department grant, a named user.
    """INSERT INTO document_acl (id, org_id, document_id, principal_role, grant_scope,
                                 granted_by, granted_at)
       SELECT gen_random_uuid(), :org, d.id, 'manager', 'DEPARTMENT',
              (SELECT id FROM users WHERE org_id = :org LIMIT 1), now()
       FROM documents d WHERE d.org_id = :org
         AND d.access_level IN ('ROLE_RESTRICTED', 'NAMED_RESTRICTED')""",
    """INSERT INTO document_acl (id, org_id, document_id, principal_department_id, grant_scope,
                                 granted_by, granted_at)
       SELECT gen_random_uuid(), :org, d.id, d.department_id, 'DEPARTMENT',
              (SELECT id FROM users WHERE org_id = :org LIMIT 1), now()
       FROM documents d WHERE d.org_id = :org AND d.access_level = 'ROLE_RESTRICTED'""",
    """INSERT INTO document_acl (id, org_id, document_id, principal_user_id, grant_scope,
                                 granted_by, granted_at)
       SELECT gen_random_uuid(), :org, d.id,
              (SELECT id FROM users WHERE org_id = :org
               OFFSET abs(hashtext(d.id::text)) % :users LIMIT 1),
              'DEPARTMENT', (SELECT id FROM users WHERE org_id = :org LIMIT 1), now()
       FROM documents d WHERE d.org_id = :org AND d.access_level = 'NAMED_RESTRICTED'""",
    """INSERT INTO conversations (id, org_id, user_id)
       SELECT gen_random_uuid(), :org, u.id FROM users u WHERE u.org_id = :org
       LIMIT :conversations""",
    """INSERT INTO messages (id, org_id, conversation_id, role, content, citations, created_at)
       SELECT gen_random_uuid(), :org, c.id,
              CASE WHEN i % 2 = 0 THEN 'user' ELSE 'assistant' END, 'turn ' || i, '[]',
              now() - make_interval(mins => i)
       FROM conversations c, generate_series(1, :messages_per_conversation) i
       WHERE c.org_id = :org""",
    """INSERT INTO audit_logs (id, org_id, action, detail, created_at)
       SELECT gen_random_uuid(), :org, 'auth.login', '{}', now() - make_interval(mins => i)
       FROM generate_series(1, :audit_logs) i""",
    """INSERT INTO llm_usage (id, org_id, provider, model, operation, created_at)
       SELECT gen_random_uuid(), :org, 'gemini', 'gemini-3.5-flash-lite',
              (ARRAY['generate', 'embed', 'rerank'])[1 + i % 3],
              now() - make_interval(mins => i * 2)
       FROM generate_series(1, :llm_usage) i""",
    """INSERT INTO failed_tasks (id, org_id, kind, reference_id, error, attempts, status,
                                 resolution)
       SELECT gen_random_uuid(), :org, 'ingestion', gen_random_uuid(), 'EmbeddingError', 5,
              CASE WHEN i % 2 = 0 THEN 'dead' ELSE 'closed' END,
              CASE WHEN i % 2 = 0 THEN NULL ELSE 'replayed' END
       FROM generate_series(1, :failed_tasks) i""",
]


async def seed(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    if (await session.execute(text("SELECT count(*) FROM organizations"))).scalar_one():
        sys.exit("refusing: this database has organizations; use an empty scratch database")
    orgs = []
    for n in range(ORGS):
        org = uuid.uuid4()
        await session.execute(
            text(
                "INSERT INTO organizations (id, name, slug, is_active) VALUES (:id, :n, :n, true)"
            ),
            {"id": org, "n": f"explain-{n}"},
        )
        for stmt in SEED:
            await session.execute(text(stmt), {"org": org, "tag": f"o{n}", **PER_ORG})
        orgs.append(org)
    await session.commit()
    await session.execute(text("ANALYZE"))
    org = orgs[0]
    # A manager: the widest grant check (role, department and named-user grants all apply).
    user = (
        await session.execute(
            text(
                "SELECT u.id FROM users u JOIN user_roles ur ON ur.user_id = u.id "
                "JOIN roles r ON r.id = ur.role_id WHERE u.org_id = :o AND r.name = 'manager' "
                "LIMIT 1"
            ),
            {"o": org},
        )
    ).scalar_one()
    conversation = (
        await session.execute(
            text("SELECT id FROM conversations WHERE org_id = :o AND user_id = :u"),
            {"o": org, "u": user},
        )
    ).scalar_one_or_none() or (
        await session.execute(
            text("SELECT id FROM conversations WHERE org_id = :o LIMIT 1"), {"o": org}
        )
    ).scalar_one()
    return org, user, conversation


class Recorder:
    """Records the SELECTs sent while a named hot path runs."""

    def __init__(self) -> None:
        self.label = ""
        self.statements: list[tuple[str, str, Any]] = []

    def __call__(self, conn: Any, cursor: Any, statement: str, params: Any, *_: Any) -> None:
        if self.label and statement.lstrip().upper().startswith("SELECT"):
            self.statements.append((self.label, statement, params))


async def main() -> None:
    settings = Settings(database_url=os.environ["DATABASE_URL"], db_statement_timeout_ms=0)
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    async with factory() as session:
        org, user, conversation = await seed(session)

    recorder = Recorder()
    event.listen(Engine, "before_cursor_execute", recorder)
    now = datetime.now(UTC)
    params = PageParams(page=1, size=20)
    paths: dict[str, Callable[[AsyncSession], Awaitable[object]]] = {
        "answer: resolve the retrieval scope (every question)": lambda s: resolve_scope(
            s, org_id=org, user_id=user
        ),
        "follow-up: load the conversation and its recent turns": lambda s: _history(
            s, org, user, conversation
        ),
        "conversation list (first page)": lambda s: ConversationRepository(s, org).list_for_user(
            user, params
        ),
        "audit log (first page)": lambda s: AuditLogRepository(s, org).list_page(params),
        "cost report (30 days, by model)": lambda s: UsageRepository(s, org).by_model(
            now - timedelta(days=30), now
        ),
        "cost report (30 days, by day)": lambda s: UsageRepository(s, org).by_day(
            now - timedelta(days=30), now
        ),
        "dead letters (first page)": lambda s: list_failed_tasks(s, org, params, status="dead"),
    }
    for label, run in paths.items():
        recorder.label = label
        async with factory() as session:
            await run(session)
    recorder.label = "ingestion dispatcher (every 20 s, all organizations)"
    await dispatch_pending_jobs(settings=settings)  # nothing is due: no task is sent
    recorder.label = ""
    event.remove(Engine, "before_cursor_execute", recorder)

    async with engine.connect() as conn:
        for label, statement, bound in recorder.statements:
            plan = await conn.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, COSTS OFF, SUMMARY ON) " + statement, bound
            )
            print(f"## {label}\n\n```sql\n{statement.strip()}\n```\n\n```")
            print("\n".join(row[0] for row in plan))
            print("```\n")
    await engine.dispose()


async def _history(
    session: AsyncSession, org: uuid.UUID, user: uuid.UUID, conversation: uuid.UUID
) -> None:
    await ConversationRepository(session, org).get_for_user(conversation, user)
    await MessageRepository(session, org).recent_turns(conversation, limit=6)


if __name__ == "__main__":
    asyncio.run(main())
