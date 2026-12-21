#!/usr/bin/env bash
# Back up NexusAI (P9-06): Postgres as a pg_dump custom-format archive and each Qdrant
# collection as a snapshot, plus a manifest (row counts, point counts, checksums) that
# restore.sh verifies a restore against.
#
#   scripts/backup.sh [OUT_ROOT]          # default ./backups; writes OUT_ROOT/<UTC timestamp>/
#
# PGDATABASE (default nexusai), QDRANT_URL, QDRANT_API_KEY, QDRANT_COLLECTIONS (default: the
# hybrid and legacy collections), PG_MODE: see backup_lib.sh.
#
# Postgres and Qdrant are not snapshotted atomically together. Ingestion is the only writer to
# both, so stop the worker and its dispatcher for the few seconds a backup takes; otherwise the
# manifest counts may disagree with the archives. restore.sh's consistency check finds any drift.
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/backup_lib.sh

PGDATABASE="${PGDATABASE:-nexusai}"
QDRANT_COLLECTIONS="${QDRANT_COLLECTIONS:-nexusai_documents_v2 nexusai_documents}"
OUT="${1:-${BACKUP_DIR:-./backups}}/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"
umask 077  # the archive holds every tenant's data

log "postgres: dumping $PGDATABASE"
pg pg_dump -d "$PGDATABASE" -Fc --no-owner >"$OUT/postgres.dump"
pg_value "$PGDATABASE" "SELECT version_num FROM alembic_version" >"$OUT/alembic_version"
pg_value "$PGDATABASE" "$PG_ROW_COUNTS" >"$OUT/row_counts"

: >"$OUT/point_counts"
for collection in $QDRANT_COLLECTIONS; do
  log "qdrant: snapshotting $collection"
  name=$(qdrant -X POST "$QDRANT_URL/collections/$collection/snapshots?wait=true" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["result"]["name"])')
  qdrant -o "$OUT/qdrant-$collection.snapshot" \
    "$QDRANT_URL/collections/$collection/snapshots/$name"
  # The copy is ours now; do not leave snapshots filling Qdrant's disk.
  qdrant -X DELETE "$QDRANT_URL/collections/$collection/snapshots/$name" >/dev/null
  echo "$collection $(qdrant_points "$collection")" >>"$OUT/point_counts"
done

echo "$PGDATABASE" >"$OUT/source_database"
(cd "$OUT" && sha256sum postgres.dump qdrant-*.snapshot >SHA256SUMS)
log "backup written to $OUT ($(du -sh "$OUT" | cut -f1))"
echo "$OUT"
