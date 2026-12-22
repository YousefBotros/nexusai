#!/usr/bin/env bash
# Smoke test of a running docker-compose.prod.yml stack (P10-02): readiness, then register, sign
# in, read the caller, list dead letters, and load the UI's sign-in page. Uses a fresh, made-up
# organization each run; makes no provider calls. CI runs it after `up --wait`.
#
#   scripts/smoke_compose.sh [api_base_url] [ui_base_url]
set -euo pipefail

API=${1:-http://127.0.0.1:${API_PORT:-8000}}
UI=${2:-http://127.0.0.1:${UI_PORT:-8200}}
RUN=$(python3 -c "import secrets; print(secrets.token_hex(4))")
EMAIL="admin-${RUN}@smoke.example.com"
PASSWORD="Smoke-${RUN}-Passw0rd!"

fail() { echo "smoke: FAIL: $*" >&2; exit 1; }
json() { python3 -c "import json, sys; print(json.load(sys.stdin)$1)" 2>/dev/null; }

ready=$(curl -fsS "$API/health/ready" | json '["status"]') || fail "readiness did not answer"
[ "$ready" = ready ] || fail "readiness is $ready"
echo "smoke: api ready"

curl -fsS -o /dev/null -X POST "$API/api/v1/auth/register" -H 'content-type: application/json' \
  -d "{\"organization_name\":\"Smoke ${RUN}\",\"email\":\"${EMAIL}\",\"password\":\"${PASSWORD}\",\"full_name\":\"Smoke Admin\"}" \
  || fail "register"
token=$(curl -fsS -X POST "$API/api/v1/auth/token" --data-urlencode "username=${EMAIL}" \
  --data-urlencode "password=${PASSWORD}" | json '["access_token"]') || fail "sign-in"
echo "smoke: registered and signed in"

me=$(curl -fsS "$API/api/v1/auth/me" -H "Authorization: Bearer ${token}" | json '["email"]') \
  || fail "/auth/me"
[ "$me" = "$EMAIL" ] || fail "/auth/me returned another user"
curl -fsS -o /dev/null "$API/api/v1/failed-tasks" -H "Authorization: Bearer ${token}" \
  || fail "/failed-tasks"
echo "smoke: authenticated reads ok"

code=$(curl -s -o /dev/null -w '%{http_code}' "$UI/login")
[ "$code" = 200 ] || fail "UI sign-in page answered $code"
echo "smoke: ui ok"
echo "smoke: PASS"
