# Shared by backup.sh, restore.sh and restore_drill.sh (P9-06). Sourced, not run.
#
# Postgres tools run in the compose container by default (PG_MODE=compose), so the host needs
# no client install. PG_MODE=host runs the host's pg_dump/pg_restore/psql with the standard
# libpq variables (PGHOST, PGPORT, PGUSER, PGPASSWORD or ~/.pgpass), for a managed database.

PG_MODE="${PG_MODE:-compose}"
PG_SERVICE="${PG_SERVICE:-postgres}"
PGUSER="${PGUSER:-nexus}"
QDRANT_URL="${QDRANT_URL:-http://localhost:6333}"
QDRANT_URL="${QDRANT_URL%/}"

pg() {  # pg <pg_dump|pg_restore|psql|createdb|dropdb> [args...]
  local tool=$1
  shift
  if [[ "$PG_MODE" == host ]]; then
    "$tool" "$@"
  else
    docker compose exec -T "$PG_SERVICE" "$tool" -U "$PGUSER" "$@"
  fi
}

pg_value() {  # pg_value <database> <sql>: one value, no decoration
  pg psql -X -q -v ON_ERROR_STOP=1 -d "$1" -tAc "$2"
}

pg_exists() {  # pg_exists <database>
  [[ "$(pg_value postgres "SELECT 1 FROM pg_database WHERE datname = '$1'")" == 1 ]]
}

# Exact row count of every table in the public schema, as "table count" lines.
PG_ROW_COUNTS="SELECT table_name || ' ' || (xpath('/row/c/text()', query_to_xml(
  format('SELECT count(*) AS c FROM public.%I', table_name), false, true, '')))[1]::text
  FROM information_schema.tables
  WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY table_name"

qdrant() {  # qdrant <curl args...>: the API key, when set, goes in a header, never the URL
  local auth=()
  [[ -n "${QDRANT_API_KEY:-}" ]] && auth=(-H "api-key: ${QDRANT_API_KEY}")
  curl -fsS "${auth[@]}" "$@"
}

qdrant_points() {  # qdrant_points <collection>: exact point count
  qdrant -X POST "$QDRANT_URL/collections/$1/points/count" \
    -H 'content-type: application/json' -d '{"exact": true}' |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["result"]["count"])'
}

qdrant_exists() {  # qdrant_exists <collection>
  qdrant "$QDRANT_URL/collections/$1/exists" |
    python3 -c 'import json, sys; sys.exit(0 if json.load(sys.stdin)["result"]["exists"] else 1)'
}

log() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }
