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
WORK=$(mktemp -d)

cleanup() {
  [[ "${KEEP:-0}" == 1 ]] && { log "kept: $DRILL_DB, collections *$SUFFIX, $WORK"; return; }
  log "cleanup: dropping $DRILL_DB and collections *$SUFFIX"
  pg dropdb --if-exists "$DRILL_DB" || true
  if [[ -f "${backup:-}/point_counts" ]]; then
    while read -r collection _; do
      qdrant -X DELETE "$QDRANT_URL/collections/$collection$SUFFIX" >/dev/null || true
    done <"$backup/point_counts"
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

start=$(date +%s)
backup=$(scripts/backup.sh "$WORK")
backed_up=$(date +%s)
scripts/restore.sh "$backup" "$DRILL_DB" "$SUFFIX"
log "drill passed: backup $((backed_up - start)) s, restore and verify $(($(date +%s) - backed_up)) s"
