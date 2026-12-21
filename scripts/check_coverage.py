"""Fail when a package's line coverage falls below its floor (P7-06).

    pytest --cov=nexusai --cov-report=json && python scripts/check_coverage.py coverage.json

Floors are per package, so a well-tested package cannot hide a poorly tested one in the total.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

FLOORS = {
    "src/nexusai/services/": 80.0,
    "src/nexusai/security/": 80.0,
    "src/nexusai/rag/": 80.0,
    "src/nexusai/workflows/": 80.0,
}


def package_coverage(report: dict[str, object], prefix: str) -> tuple[int, int]:
    files = report["files"]
    assert isinstance(files, dict)
    statements = covered = 0
    for path, data in files.items():
        if path.replace("\\", "/").startswith(prefix):
            summary = data["summary"]
            statements += summary["num_statements"]
            covered += summary["covered_lines"]
    return statements, covered


def main(argv: list[str]) -> int:
    report = json.loads(Path(argv[1] if len(argv) > 1 else "coverage.json").read_text())
    failed = False
    for prefix, floor in FLOORS.items():
        statements, covered = package_coverage(report, prefix)
        percent = 100.0 * covered / statements if statements else 0.0
        ok = statements > 0 and percent >= floor
        failed |= not ok
        print(f"{prefix:28} {percent:6.1f}%  (floor {floor:.0f}%)  {'ok' if ok else 'FAIL'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
