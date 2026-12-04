"""Run the real Alembic migrations on Postgres (they use Postgres-specific DDL)."""

import asyncio
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from tests.conftest import IS_POSTGRES, TEST_DATABASE_URL

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not IS_POSTGRES, reason="needs TEST_DATABASE_URL=postgresql+asyncpg://..."),
]

ROOT = Path(__file__).resolve().parents[2]


def _reset_schema() -> None:
    async def run() -> None:
        engine = create_async_engine(TEST_DATABASE_URL)
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await engine.dispose()

    asyncio.run(run())


def _config() -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL.replace("%", "%%"))
    return cfg


def test_upgrade_check_downgrade_cycle() -> None:
    cfg = _config()
    _reset_schema()
    try:
        command.upgrade(cfg, "head")
        command.check(cfg)  # raises if models drifted from migrations
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
    finally:
        _reset_schema()


def test_roles_are_seeded_by_migration() -> None:
    cfg = _config()
    _reset_schema()
    try:
        command.upgrade(cfg, "head")

        async def names() -> set[str]:
            engine = create_async_engine(TEST_DATABASE_URL)
            async with engine.connect() as conn:
                rows = (await conn.execute(text("select name from roles"))).scalars().all()
            await engine.dispose()
            return set(rows)

        assert asyncio.run(names()) == {"employee", "manager", "dept_admin", "org_admin", "auditor"}
    finally:
        _reset_schema()


# ---- Phase 2 migration safety (0003) ------------------------------------------
MIGRATION_0003 = ROOT / "src/nexusai/db/migrations/versions/0003_document_identity_versions_acl.py"


def _run_sql(*statements: str) -> None:
    async def run() -> None:
        engine = create_async_engine(TEST_DATABASE_URL)
        async with engine.begin() as conn:
            for statement in statements:
                await conn.execute(text(statement))
        await engine.dispose()

    asyncio.run(run())


def _catalog_snapshot() -> list[tuple[object, ...]]:
    """Every column, constraint and index in the public schema (alembic_version excluded)."""
    queries = [
        "select table_name, column_name, data_type, is_nullable, coalesce(column_default,'') "
        "from information_schema.columns "
        "where table_schema='public' and table_name<>'alembic_version'",
        "select conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
        "from pg_constraint where connamespace='public'::regnamespace "
        "and conrelid::regclass::text<>'alembic_version'",
        "select tablename, indexname, indexdef from pg_indexes where schemaname='public' "
        "and tablename<>'alembic_version'",
    ]
    rows: list[tuple[object, ...]] = []

    async def run() -> None:
        engine = create_async_engine(TEST_DATABASE_URL)
        async with engine.connect() as conn:
            for query in queries:
                rows.extend(tuple(r) for r in (await conn.execute(text(query))).all())
        await engine.dispose()

    asyncio.run(run())
    return sorted(rows, key=repr)


def test_downgrade_restores_the_phase1_schema_exactly() -> None:
    cfg = _config()
    _reset_schema()
    try:
        command.upgrade(cfg, "0002")
        before = _catalog_snapshot()
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "0002")
        assert _catalog_snapshot() == before
        command.upgrade(cfg, "head")
    finally:
        _reset_schema()


def test_upgrade_refuses_when_documents_contains_rows() -> None:
    cfg = _config()
    _reset_schema()
    try:
        command.upgrade(cfg, "0002")
        org = str(uuid.uuid4())
        _run_sql(
            f"insert into organizations (id, name, slug, is_active, created_at, updated_at) "
            f"values ('{org}', 'Guard', 'guard', true, now(), now())",
            f"insert into documents (id, org_id, title, filename, content_type, size_bytes, "
            f"sha256, status, current_version, created_at, updated_at) "
            f"values ('{uuid.uuid4()}', '{org}', 't', 'f.pdf', 'application/pdf', 1, "
            f"'{'a' * 64}', 'uploaded', 1, now(), now())",
        )
        with pytest.raises(Exception, match="Refusing to upgrade"):
            command.upgrade(cfg, "head")
        assert _run_count("documents") == 1  # nothing was dropped
    finally:
        _reset_schema()


def test_upgrade_refuses_when_another_table_references_documents() -> None:
    cfg = _config()
    _reset_schema()
    try:
        command.upgrade(cfg, "0002")
        _run_sql(
            "create table external_refs (id uuid primary key, "
            "document_id uuid references documents(id))"
        )
        with pytest.raises(Exception, match="referenced by"):
            command.upgrade(cfg, "head")
    finally:
        _reset_schema()


def test_downgrade_refuses_to_discard_phase2_rows() -> None:
    cfg = _config()
    _reset_schema()
    try:
        command.upgrade(cfg, "head")
        org = str(uuid.uuid4())
        dept = str(uuid.uuid4())
        _run_sql(
            f"insert into organizations (id, name, slug, is_active, created_at, updated_at) "
            f"values ('{org}', 'Keep', 'keep', true, now(), now())",
            f"insert into departments (id, org_id, name, created_at, updated_at) "
            f"values ('{dept}', '{org}', 'HR', now(), now())",
            f"insert into documents (id, org_id, department_id, external_id, title, "
            f"document_type, classification, access_level, lifecycle_status, "
            f"unresolved_supersession_refs, manifest_snapshot, created_at, updated_at) "
            f"values ('{uuid.uuid4()}', '{org}', '{dept}', 'KEEP-1', 't', 'policy', "
            f"'INTERNAL', 'ALL_EMPLOYEES', 'CURRENT', '[]', '{{}}', now(), now())",
        )
        with pytest.raises(Exception, match="Refusing to downgrade"):
            command.downgrade(cfg, "0002")
        assert _run_count("documents") == 1
    finally:
        _reset_schema()


def _run_count(table: str) -> int:
    result: list[int] = []

    async def run() -> None:
        engine = create_async_engine(TEST_DATABASE_URL)
        async with engine.connect() as conn:
            result.append((await conn.execute(text(f"select count(*) from {table}"))).scalar_one())
        await engine.dispose()

    asyncio.run(run())
    return result[0]


def test_migration_0003_has_no_cascading_drops() -> None:
    """Only the organization FK pattern (ON DELETE CASCADE, as in Phase 1) may mention CASCADE."""
    source = MIGRATION_0003.read_text(encoding="utf-8")
    assert "cascade=True" not in source.lower()
    for line in source.splitlines():
        if "CASCADE" in line.upper():
            assert 'ondelete="CASCADE"' in line, line


# ---- migration 0004 ---------------------------------------------------------------
def test_migration_0004_round_trip_restores_the_0003_catalog() -> None:
    cfg = _config()
    _reset_schema()
    try:
        command.upgrade(cfg, "0003")
        before = _catalog_snapshot()
        command.upgrade(cfg, "0004")
        command.downgrade(cfg, "0003")
        assert _catalog_snapshot() == before
        command.upgrade(cfg, "head")
    finally:
        _reset_schema()


def test_migration_0004_refuses_when_active_duplicates_already_exist() -> None:
    cfg = _config()
    _reset_schema()
    try:
        command.upgrade(cfg, "0003")
        org, dept = str(uuid.uuid4()), str(uuid.uuid4())
        statements = [
            f"insert into organizations (id, name, slug, is_active, created_at, updated_at) "
            f"values ('{org}', 'Dup', 'dup', true, now(), now())",
            f"insert into departments (id, org_id, name, created_at, updated_at) "
            f"values ('{dept}', '{org}', 'HR', now(), now())",
        ]
        for _ in range(2):
            doc = str(uuid.uuid4())
            columns = (
                "id, org_id, department_id, external_id, title, document_type, classification, "
                "access_level, lifecycle_status, unresolved_supersession_refs, manifest_snapshot, "
                "created_at, updated_at"
            )
            statements.append(
                f"insert into documents ({columns}) values ('{doc}', '{org}', '{dept}', "
                f"'DUP-{doc[:6]}', 't', 'policy', 'INTERNAL', 'NEEDS_REVIEW', 'UNDETERMINED', "
                "'[]', '{}', now(), now())"
            )
            version_columns = (
                "id, org_id, document_id, version_number, ingestion_status, is_current, filename, "
                "file_type, size_bytes, content_sha256, security_flags, "
                "injection_patterns_matched, created_at, updated_at"
            )
            statements.append(
                f"insert into document_versions ({version_columns}) values "
                f"('{uuid.uuid4()}', '{org}', '{doc}', 1, 'QUEUED', false, 'f.pdf', 'PDF', 1, "
                f"'{'c' * 64}', '[]', '[]', now(), now())"
            )
        _run_sql(*statements)
        with pytest.raises(Exception, match="Refusing to create"):
            command.upgrade(cfg, "0004")
    finally:
        _reset_schema()
