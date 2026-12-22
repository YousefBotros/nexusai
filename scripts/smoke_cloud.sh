#!/usr/bin/env bash
# Runs scripts/smoke_cloud.py (P10-05): login, upload, ask, cited answer, claim, approve, ERP.
# Uses the project's virtualenv when there is one; otherwise uv, with only httpx installed, so
# a CI runner does not need the whole project.
#
#   scripts/smoke_cloud.sh setup https://<api>
#   scripts/smoke_cloud.sh run https://<api> --ui https://<ui>
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
if [ -x "$root/.venv/bin/python" ]; then
  exec "$root/.venv/bin/python" "$root/scripts/smoke_cloud.py" "$@"
fi
exec uv run --no-project --with "httpx==0.29.0" python "$root/scripts/smoke_cloud.py" "$@"
