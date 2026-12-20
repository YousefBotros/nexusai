"""Static guard: the inventory package contains no write-capable calls or SQL statements."""

from __future__ import annotations

import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[3] / "src" / "nexusai" / "ops"
FORBIDDEN_CALLS = [
    r"\.upsert\(",
    r"\.delete\(",
    r"\.set_payload\(",
    r"\.update_vectors\(",
    r"\.create_collection\(",
    r"\.delete_collection\(",
    r"\.update_collection\b",
    r"\.update_collection_aliases\(",
    r"\.create_alias\(",
    r"\.create_snapshot\(",
    r"\.recover_snapshot\(",
    r"\.delete_snapshot\(",
    r"\.create_payload_index\(",
    r"\.delete_payload_index\(",
    r"\.commit\(",
    r"\.add\(",
    r"\.merge\(",
    r"\.execute_write",
]
FORBIDDEN_SQL = [
    r"\bINSERT\b",
    r"\bUPDATE\s+\w",
    r"\bDELETE\s+FROM\b",
    r"\bALTER\b",
    r"\bDROP\b",
    r"\bCREATE\b",
    r"\bTRUNCATE\b",
    r"\bGRANT\b",
]
FORBIDDEN_IMPORTS = [
    "from qdrant_client import QdrantClient",
    "nexusai.ingestion.vector_store",
    "nexusai.rag.hybrid",
    "nexusai.ingestion.staging",
    "nexusai.ingestion.runner",
]


def _sources() -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in PACKAGE.glob("*.py")}


def _code_without_docstrings(source: str) -> str:
    """Code only: triple-quoted strings and single-line string literals are removed, so a word such
    as INSERT in descriptive text cannot be mistaken for a statement."""
    without_blocks = re.sub(r'"""[\s\S]*?"""', "", source)
    return re.sub(r"\"[^\"\n]*\"|'[^'\n]*'", '""', without_blocks)


def test_no_write_capable_method_is_called() -> None:
    for name, source in _sources().items():
        code = _code_without_docstrings(source)
        for pattern in FORBIDDEN_CALLS:
            assert not re.search(pattern, code), f"{name} matches {pattern}"


def test_no_sql_statement_writes() -> None:
    """Only the SQL actually passed to text(...) is checked, because that is what would run."""
    for name, source in _sources().items():
        for statement in SQL_CALL.findall(source):
            for pattern in FORBIDDEN_SQL:
                assert not re.search(pattern, statement, re.IGNORECASE), f"{name}: {statement!r}"


def test_the_package_does_not_import_write_paths() -> None:
    for name, source in _sources().items():
        for forbidden in FORBIDDEN_IMPORTS:
            assert forbidden not in source, f"{name} imports {forbidden}"


SQL_CALL = re.compile(r"""text\(\s*f?["']([^"']+)["']""")
ALLOWED_STATEMENT_START = ("SELECT", "SHOW", "SET TRANSACTION", "SET LOCAL")


def test_every_sql_statement_is_a_read_or_a_transaction_setting() -> None:
    """Each text(...) statement must be a read (SELECT, SHOW) or a transaction setting (SET ...)."""
    source = (PACKAGE / "retrieval_inventory.py").read_text(encoding="utf-8")
    statements = SQL_CALL.findall(source)
    assert statements, "expected SQL statements in the module"
    for statement in statements:
        assert statement.lstrip().upper().startswith(ALLOWED_STATEMENT_START), statement


def test_the_documented_guarantees_match_the_statements_the_code_runs() -> None:
    from nexusai.ops.retrieval_inventory import POSTGRES_QUERIES, READ_ONLY_GUARANTEES

    described = " ".join(READ_ONLY_GUARANTEES)
    for phrase in ("READ ONLY", "SET TRANSACTION", "SET LOCAL", "SELECT", "SHOW", "rolled back"):
        assert phrase in described, phrase
    for _, sql in POSTGRES_QUERIES.values():
        assert sql.upper().startswith("SELECT"), sql
