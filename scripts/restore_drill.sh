#!/usr/bin/env bash
# The restore drill (P9-06): back up the live stack, restore into scratch names, verify, clean
# up. Reads the live database and collections; writes only to the scratch names (and the
# temporary snapshot backup.sh deletes again).
#
#   scripts/restore_drill.sh            # KEEP=1 keeps the scratch copies and the backup
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/backup_lib.sh

DRILL_DB="${DRILL_DB:-nexusai_restore_drill}"
SUFFIX="${DRILL_SUFFIX:-_restore_drill}"
COLLECTIONS="${QDRANT_COLLECTIONS:-nexusai_documents_v2 nexusai_documents}"

# Refuse before anything is created, and before the cleanup trap exists: the trap drops the
# scratch names, so they must be names this run is about to create, never existing ones.
[[ -n "$SUFFIX" ]] || { echo "refusing: empty DRILL_SUFFIX" >&2; exit 1; }
[[ "$DRILL_DB" != "${PGDATABASE:-nexusai}" ]] ||
  { echo "refusing: DRILL_DB is the database being backed up" >&2; exit 1; }
pg_exists "$DRILL_DB" && { echo "refusing: database $DRILL_DB exists" >&2; exit 1; }
for collection in $COLLECTIONS; do
  qdrant_exists "$collection$SUFFIX" &&
    { echo "refusing: collection $collection$SUFFIX exists" >&2; exit 1; }
done
WORK=$(mktemp -d)

cleanup() {
  [[ "${KEEP:-0}" == 1 ]] && { log "kept: $DRILL_DB, collections *$SUFFIX, $WORK"; return; }
  log "cleanup: dropping $DRILL_DB and collections *$SUFFIX"
  # Only names checked absent above, so only what this run created.
  pg dropdb --if-exists "$DRILL_DB" || true
  for collection in $COLLECTIONS; do
    qdrant -X DELETE "$QDRANT_URL/collections/$collection$SUFFIX" >/dev/null || true
  done
  rm -rf "$WORK"
}
trap cleanup EXIT

start=$(date +%s)
backup=$(QDRANT_COLLECTIONS="$COLLECTIONS" scripts/backup.sh "$WORK")
backed_up=$(date +%s)
scripts/restore.sh "$backup" "$DRILL_DB" "$SUFFIX"
log "drill passed: backup $((backed_up - start)) s, restore and verify $(($(date +%s) - backed_up)) s"
