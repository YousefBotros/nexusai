#!/usr/bin/env bash
# Restore a backup.sh backup into NEW names and verify it (P9-06).
#
#   scripts/restore.sh BACKUP_DIR TARGET_DATABASE COLLECTION_SUFFIX
#
# It never overwrites: it refuses a target database or collection that already exists, and an
# empty suffix. To recover for real, restore into new names, check the report, then point
# DATABASE_URL, QDRANT_COLLECTION and QDRANT_HYBRID_COLLECTION at them and restart.
#
# Verified after the restore: checksums before, then the migration revision, the exact row
# count of every table and the point count of every collection against the manifest, and that
# every current document version in Postgres has points in the hybrid collection.
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/backup_lib.sh

BACKUP=${1:?backup directory}
TARGET_DB=${2:?target database}
SUFFIX=${3:?collection suffix (for example _restored)}
HYBRID="${QDRANT_HYBRID_COLLECTION:-nexusai_documents_v2}"

[[ "$TARGET_DB" != "$(cat "$BACKUP/source_database")" ]] || {
  echo "refusing: $TARGET_DB is the database this backup was taken from" >&2
  exit 1
}
pg_exists "$TARGET_DB" && { echo "refusing: database $TARGET_DB exists" >&2; exit 1; }
while read -r collection _; do
  qdrant_exists "$collection$SUFFIX" &&
    { echo "refusing: collection $collection$SUFFIX exists" >&2; exit 1; }
done <"$BACKUP/point_counts"

log "checking checksums"
(cd "$BACKUP" && sha256sum --quiet -c SHA256SUMS)

log "postgres: restoring into $TARGET_DB"
pg createdb "$TARGET_DB"
pg pg_restore --no-owner --exit-on-error -d "$TARGET_DB" <"$BACKUP/postgres.dump"

while read -r collection _; do
  log "qdrant: restoring $collection as $collection$SUFFIX"
  qdrant -X POST -F "snapshot=@$BACKUP/qdrant-$collection.snapshot" \
    "$QDRANT_URL/collections/$collection$SUFFIX/snapshots/upload?priority=snapshot&wait=true" \
    >/dev/null
done <"$BACKUP/point_counts"

failures=0
check() {  # check <what> <expected> <actual>
  if [[ "$2" == "$3" ]]; then
    log "ok    $1"
  else
    log "FAIL  $1: expected $2, got $3"
    failures=$((failures + 1))
  fi
}

check "migration revision" "$(cat "$BACKUP/alembic_version")" \
  "$(pg_value "$TARGET_DB" "SELECT version_num FROM alembic_version")"
# Report only the tables that differ, as "table backup -> restored".
differing=$(join -a1 -a2 -e missing -o 0,1.2,2.2 "$BACKUP/row_counts" \
  <(pg_value "$TARGET_DB" "$PG_ROW_COUNTS") | awk '$2 != $3 {print $1, $2, "->", $3}')
check "row counts of $(wc -l <"$BACKUP/row_counts") tables" "" "$differing"
while read -r collection expected; do
  check "points in $collection$SUFFIX" "$expected" "$(qdrant_points "$collection$SUFFIX")"
done <"$BACKUP/point_counts"

# Every current version must be searchable. Points of versions that are not current are
# reported but expected: they are flagged out of retrieval, not deleted.
pg_value "$TARGET_DB" "SELECT id FROM document_versions WHERE is_current" |
  sort >"$BACKUP/.current_versions"
qdrant_versions=$(python3 - "$QDRANT_URL/collections/$HYBRID$SUFFIX/points/scroll" <<'PY'
import json, os, sys, urllib.request

url, offset, seen = sys.argv[1], None, set()
headers = {"content-type": "application/json"}
if os.environ.get("QDRANT_API_KEY"):
    headers["api-key"] = os.environ["QDRANT_API_KEY"]
while True:
    body = {"limit": 1000, "with_payload": ["document_version_id"], "with_vector": False}
    if offset is not None:
        body["offset"] = offset
    req = urllib.request.Request(url, json.dumps(body).encode(), headers)
    result = json.load(urllib.request.urlopen(req, timeout=30))["result"]
    seen.update(p["payload"]["document_version_id"] for p in result["points"])
    offset = result.get("next_page_offset")
    if offset is None:
        break
print("\n".join(sorted(seen)))
PY
)
missing=$(comm -23 "$BACKUP/.current_versions" <(echo "$qdrant_versions") | grep -c . || true)
extra=$(comm -13 "$BACKUP/.current_versions" <(echo "$qdrant_versions") | grep -c . || true)
rm -f "$BACKUP/.current_versions"
check "current versions without points in $HYBRID$SUFFIX" 0 "$missing"
log "info  versions with points that are not current (old versions, expected): $extra"

if ((failures)); then
  log "restore verification FAILED ($failures check(s))"
  exit 1
fi
log "restore verified: $TARGET_DB and collections *$SUFFIX"
