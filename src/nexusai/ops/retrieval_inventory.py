"""Read-only inventory of live retrieval state (Task 1b-0).

Reads Qdrant through ReadOnlyQdrant (read endpoints only) and PostgreSQL through one READ ONLY,
REPEATABLE READ transaction containing only SELECT statements. It reports what it verified, what
is unavailable, and what it could not confirm. It never writes to either system.

Existence is three-valued for every expected collection: `present` and `not_found` are reported
only after a successful Qdrant listing; otherwise the status is `unknown`.

Database connection details are limited to the database name, driver and server version. The
username, password, host and query parameters are never stored in the report, and any error text is
scrubbed of the password and of the full connection string.

    uv run python -m nexusai.ops.retrieval_inventory --json-out inventory.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from nexusai.core.config import Settings, get_settings
from nexusai.ops.qdrant_readonly import QdrantUnavailable, ReadOnlyQdrant, ReadOnlyViolation

TOOL = "nexusai.ops.retrieval_inventory"
MARKER_RECORD_TYPE = "nexusai_collection_config"
LEGACY_FIELDS = ("document_type", "effective_date_int")
REGISTRY_TABLE = "retrieval_collections"
REDACTED = "[redacted]"

READ_ONLY_GUARANTEES = [
    "Qdrant: only GET on /, /readyz, /collections, /collections/{name}, "
    "/collections/{name}/aliases, /collections/{name}/snapshots, /aliases, and "
    "POST /collections/{name}/points/count (body: filter only).",
    "PostgreSQL: one READ ONLY transaction. Its first statements are SET TRANSACTION "
    "ISOLATION LEVEL REPEATABLE READ READ ONLY and SET LOCAL statement_timeout. Every later "
    "statement is a read-only SELECT or SHOW. No INSERT, UPDATE, DELETE, DDL, or migration is "
    "issued, and the transaction is rolled back.",
    "No collection, alias, snapshot, point, or row is created, changed, or deleted.",
    "No migration is run and no service is started.",
]


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"status": "verified", "detail": None, "data": data}


def _item(
    status: str, detail: str | None = None, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {"status": status, "detail": detail, "data": data or {}}


def _describe_vectors(config: dict[str, Any]) -> dict[str, Any]:
    vectors = (config.get("params") or {}).get("vectors") or {}
    if "size" in vectors:  # unnamed single vector
        return {"": {"size": vectors.get("size"), "distance": vectors.get("distance")}}
    return {
        name: {"size": v.get("size"), "distance": v.get("distance")} for name, v in vectors.items()
    }


def _describe_sparse(config: dict[str, Any]) -> dict[str, Any]:
    sparse = (config.get("params") or {}).get("sparse_vectors") or {}
    return {name: {"modifier": v.get("modifier") or "none"} for name, v in sparse.items()}


def describe_collection(client: ReadOnlyQdrant, name: str, aliases: list[str]) -> dict[str, Any]:
    info = client.collection_info(name)
    config = info.get("config") or {}
    payload_schema = info.get("payload_schema") or {}
    exact_points = client.count(name)
    marker = client.count(
        name, filter_={"must": [{"key": "record_type", "match": {"value": MARKER_RECORD_TYPE}}]}
    )
    legacy_gaps = {
        field_name: client.count(name, filter_={"must": [{"is_empty": {"key": field_name}}]})
        for field_name in LEGACY_FIELDS
    }
    return {
        "status": info.get("status"),
        "points_count_reported": info.get("points_count"),
        "points_count_exact": exact_points,
        "vectors": _describe_vectors(config),
        "sparse_vectors": _describe_sparse(config),
        "payload_indexes": {
            k: (v.get("data_type") if isinstance(v, dict) else str(v))
            for k, v in payload_schema.items()
        },
        "configuration_marker_points": marker,
        "points_missing_field": legacy_gaps,
        "aliases": aliases,
        "snapshots": client.snapshots(name),
    }


def _known_status(
    known: list[str], *, listing_ok: bool, present: set[str]
) -> dict[str, dict[str, str]]:
    """Three-valued existence. `not_found` is reported only after a successful listing."""
    out: dict[str, dict[str, Any]] = {}
    for name in known:
        if not listing_ok:
            out[name] = {
                "status": "unknown",
                "detail": "Qdrant listing unavailable; existence not verified",
            }
        elif name in present:
            out[name] = {"status": "present", "detail": None}
        else:
            out[name] = {"status": "not_found", "detail": "absent from a successful Qdrant listing"}
    return out


def collect_qdrant(client: ReadOnlyQdrant, known: list[str]) -> dict[str, Any]:
    try:
        version = client.version()
    except QdrantUnavailable as exc:
        return {
            "reachable": _item("unavailable", str(exc)),
            "collections": {},
            "aliases": _item("unavailable", "Qdrant unreachable"),
            "known_collections": _known_status(known, listing_ok=False, present=set()),
            "unverified": [
                "Collections, vector configuration, payload indexes, point counts, "
                "aliases and snapshots: Qdrant unreachable."
            ],
        }
    try:
        names = client.list_collections()
        all_aliases = client.all_aliases()
    except (QdrantUnavailable, KeyError, TypeError, ValueError) as exc:
        return {
            "reachable": _item("error", f"{type(exc).__name__}: {exc}", {"version": version}),
            "collections": {},
            "aliases": _item("unavailable", "not listed"),
            "known_collections": _known_status(known, listing_ok=False, present=set()),
            "unverified": ["Collections and aliases: the server did not return a usable listing."],
        }
    collections: dict[str, Any] = {}
    for name in names:
        try:
            collections[name] = _ok(
                describe_collection(client, name, client.collection_aliases(name))
            )
        except (QdrantUnavailable, ReadOnlyViolation, KeyError, TypeError, ValueError) as exc:
            collections[name] = _item("error", f"{type(exc).__name__}: {exc}")
    return {
        "reachable": _ok({"version": version}),
        "collections": collections,
        "aliases": _ok({"aliases": all_aliases}),
        "known_collections": _known_status(known, listing_ok=True, present=set(names)),
        "unverified": [],
    }


POSTGRES_QUERIES: dict[str, tuple[str, str]] = {
    "alembic_version": ("alembic_version", "SELECT version_num FROM alembic_version"),
    "document_versions_by_status": (
        "document_versions",
        "SELECT ingestion_status, is_current, count(*) AS n FROM document_versions "
        "GROUP BY ingestion_status, is_current ORDER BY ingestion_status, is_current",
    ),
    "ingestion_jobs_by_status": (
        "ingestion_jobs",
        "SELECT status, count(*) AS n FROM ingestion_jobs GROUP BY status ORDER BY status",
    ),
    "documents_without_current_ready_version": (
        "document_versions",
        "SELECT count(*) AS n FROM documents d WHERE NOT EXISTS ("
        "SELECT 1 FROM document_versions v WHERE v.document_id = d.id AND v.is_current "
        "AND v.ingestion_status = 'READY')",
    ),
    "retrieval_collections_registry": (
        REGISTRY_TABLE,
        "SELECT physical_name, status, schema_version FROM retrieval_collections "
        "ORDER BY physical_name",
    ),
}


def connection_secrets(database_url: str) -> list[str]:
    """Every value in the connection string that must never leave the tool.

    Covers the whole URL, the username, password and host, and every query-parameter value (raw and
    URL-decoded), whatever its key, because a key can be a token as easily as a password.
    """
    url = make_url(database_url)
    candidates: list[str] = [database_url, url.username or "", url.password or "", url.host or ""]
    raw_query = database_url.split("?", 1)[1] if "?" in database_url else ""
    for pair in raw_query.split("&"):
        if "=" in pair:
            raw_value = pair.split("=", 1)[1]
            candidates.extend([raw_value, unquote(raw_value)])
    for value in url.query.values():
        candidates.extend(str(item) for item in (value if isinstance(value, tuple) else (value,)))
    unique = sorted({c for c in candidates if c}, key=len, reverse=True)
    return unique


def scrub(value: str, database_url: str) -> str:
    """Remove every connection secret from text leaving the tool.

    The full URL is removed first, literally. Each other secret is removed only where it stands as a
    whole token, so a username such as 'postgres' does not mangle the driver name 'postgresql'.
    """
    cleaned = value.replace(database_url, REDACTED)
    for secret in connection_secrets(database_url):
        if secret == database_url:
            continue
        pattern = r"(?<![A-Za-z0-9_])" + re.escape(secret) + r"(?![A-Za-z0-9_])"
        cleaned = re.sub(pattern, REDACTED, cleaned)
    return cleaned


def _first_line(exc: BaseException) -> str:
    lines = str(exc).splitlines()
    return lines[0][:200] if lines else type(exc).__name__


async def collect_postgres(database_url: str, *, timeout_s: float) -> dict[str, Any]:
    url = make_url(database_url)
    safe_meta = {"driver": url.drivername, "database": url.database}
    engine = None
    try:
        engine = create_async_engine(database_url, poolclass=NullPool)
        async with engine.connect() as conn:
            # The first statement fixes the transaction's snapshot and forbids writes.
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            await conn.execute(text(f"SET LOCAL statement_timeout = '{int(timeout_s * 1000)}ms'"))
            server_version = (await conn.execute(text("SHOW server_version"))).scalar_one()
            isolation = (await conn.execute(text("SHOW transaction_isolation"))).scalar_one()
            read_only = (await conn.execute(text("SHOW transaction_read_only"))).scalar_one()
            exists: dict[str, bool] = {}
            for table in ("alembic_version", "document_versions", "ingestion_jobs", REGISTRY_TABLE):
                exists[table] = bool(
                    (
                        await conn.execute(
                            text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"public.{table}"}
                        )
                    ).scalar_one()
                )
            queries: dict[str, dict[str, Any]] = {}
            for key, (table, sql) in POSTGRES_QUERIES.items():
                if not exists[table]:
                    queries[key] = _item("not_found", f"table {table} does not exist")
                    continue
                rows = (await conn.execute(text(sql))).mappings().all()
                queries[key] = _ok({"rows": [dict(r) for r in rows]})
            await conn.rollback()  # nothing to commit; the transaction is closed without writes
        return {
            "connection": _ok(
                {
                    **safe_meta,
                    "server_version": server_version,
                    "isolation": isolation,
                    "read_only": read_only,
                }
            ),
            "queries": queries,
            "registry_table_present": exists[REGISTRY_TABLE],
        }
    except Exception as exc:  # reported, never raised; the message is scrubbed
        return {
            "connection": _item(
                "unavailable",
                scrub(f"{type(exc).__name__}: {_first_line(exc)}", database_url),
                safe_meta,
            ),
            "queries": {},
            "registry_table_present": None,
        }
    finally:
        if engine is not None:
            await engine.dispose()


def _scrub_tree(value: Any, database_url: str) -> Any:  # noqa: ANN401
    if isinstance(value, str):
        return scrub(value, database_url)
    if isinstance(value, dict):
        scrubbed: dict[str, Any] = {k: _scrub_tree(v, database_url) for k, v in value.items()}
        return scrubbed
    if isinstance(value, list):
        return [_scrub_tree(v, database_url) for v in value]
    return value


def build_report(qdrant: dict[str, Any] | None, postgres: dict[str, Any] | None) -> dict[str, Any]:
    unverified: list[str] = []
    if qdrant is not None:
        unverified.extend(qdrant.get("unverified", []))
    if postgres is not None and postgres["connection"]["status"] != "verified":
        unverified.append(
            "PostgreSQL state: " + (postgres["connection"].get("detail") or "unavailable")
        )
    return {
        "tool": TOOL,
        "generated_at": datetime.now(UTC).isoformat(),
        "read_only_guarantees": READ_ONLY_GUARANTEES,
        "qdrant": qdrant if qdrant is not None else {"skipped": True},
        "postgres": postgres if postgres is not None else {"skipped": True},
        "unverified": unverified,
    }


def run(
    settings: Settings,
    *,
    qdrant_url: str,
    qdrant_timeout: float,
    skip_qdrant: bool,
    skip_postgres: bool,
    known: list[str],
    pg_timeout: float,
) -> dict[str, Any]:
    qdrant = None
    if not skip_qdrant:
        client = ReadOnlyQdrant(
            qdrant_url, api_key=settings.qdrant_api_key, timeout_s=qdrant_timeout
        )
        try:
            qdrant = collect_qdrant(client, known)
        finally:
            client.close()
    postgres = None
    if not skip_postgres:
        postgres = asyncio.run(collect_postgres(settings.database_url, timeout_s=pg_timeout))
    report = build_report(qdrant, postgres)
    # Defence in depth: nothing in the report may reveal the connection string or password.
    scrubbed: dict[str, Any] = _scrub_tree(report, settings.database_url)
    return scrubbed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only inventory of retrieval state.")
    parser.add_argument("--qdrant-url", default=None, help="defaults to settings.qdrant_url")
    parser.add_argument("--qdrant-timeout", type=float, default=5.0)
    parser.add_argument("--pg-timeout", type=float, default=5.0)
    parser.add_argument(
        "--known",
        action="append",
        default=[],
        help="collection name to check (repeatable); reported present, not_found or unknown",
    )
    parser.add_argument("--skip-qdrant", action="store_true")
    parser.add_argument("--skip-postgres", action="store_true")
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="write the report to this local file (no service is written to)",
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    report = run(
        settings,
        qdrant_url=args.qdrant_url or settings.qdrant_url,
        qdrant_timeout=args.qdrant_timeout,
        skip_qdrant=args.skip_qdrant,
        skip_postgres=args.skip_postgres,
        known=sorted(set(args.known + [settings.qdrant_collection])),
        pg_timeout=args.pg_timeout,
    )
    rendered = json.dumps(report, indent=2, ensure_ascii=False, default=str)
    if args.json_out:
        args.json_out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
