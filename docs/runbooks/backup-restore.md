# Backup and restore (P9-06)

## What is backed up

| Store | How | File |
|---|---|---|
| Postgres (all tenant data, users, grants, audit log) | `pg_dump -Fc` | `postgres.dump` |
| Qdrant, hybrid collection (the answer path) | collection snapshot | `qdrant-nexusai_documents_v2.snapshot` |
| Qdrant, legacy dense collection | collection snapshot | `qdrant-nexusai_documents.snapshot` |

Each backup also has a manifest: the migration revision, the exact row count of every table, the
point count of every collection, the source database name and `SHA256SUMS`.

Not backed up here:

- **Redis** holds only rebuildable state: caches, rate-limit counters, revoked-token markers
  that expire with their tokens, daily token counters, and the Celery broker. Queued
  ingestion work survives in `ingestion_jobs`, which the dispatcher re-sends.
- **Uploaded source files** (`STORAGE_ROOT`) belong to the file store's own backup. Without them
  a document can still be answered from its indexed chunks but cannot be re-ingested.

## Taking a backup

```
make backup                       # = scripts/backup.sh ./backups
```

The archive holds every tenant's data. It is written with mode 0600 under `./backups/` (which is
git-ignored). Copy it off the machine, to storage with its own access control, and keep it
encrypted at rest.

Postgres and Qdrant are not snapshotted atomically together. Ingestion is the only writer to
both, so stop the Celery worker and its beat dispatcher for the few seconds a backup takes. API
traffic can continue: questions do not write to either store's indexed data.

For a managed database, set `PG_MODE=host` and the standard libpq variables (`PGHOST`,
`PGPORT`, `PGUSER`, `PGPASSWORD` or `~/.pgpass`, `PGDATABASE`). By default the Postgres tools
run inside the compose container. For a remote or secured Qdrant, set `QDRANT_URL` and
`QDRANT_API_KEY`; the key goes in a header, never the URL.

## Restoring

`scripts/restore.sh BACKUP_DIR TARGET_DATABASE COLLECTION_SUFFIX` restores into **new** names
only. It refuses:

- the database the backup was taken from;
- any database or collection that already exists;
- an archive whose checksum does not match.

So it cannot overwrite live data. After restoring it verifies the copy:

- the migration revision;
- the row count of every table;
- the point count of every collection;
- that every current document version has points in the hybrid collection.

It exits non-zero and names what differs if any of these fail.

To recover for real:

1. Stop the API and the workers.
2. Run `scripts/restore.sh <backup> nexusai_restored _restored` and check that every line is
   `ok`.
3. Point `DATABASE_URL` at `nexusai_restored`. Set `QDRANT_HYBRID_COLLECTION` to
   `nexusai_documents_v2_restored` and `QDRANT_COLLECTION` to `nexusai_documents_restored`.
4. Run `make migrate`. A backup taken at an older revision must be upgraded to the code's
   revision before the API starts.
5. Start the API and the workers. `/health/ready` must say `ready`.
6. Bump the retrieval-cache generation (`redis-cli INCR nexusai:cache:index_generation`) or flush
   the cache Redis database. Cached retrievals from before the restore must not be served.
7. Keep the old database and collections until the restored system has been checked; then drop
   them.

## The drill

```
make restore-drill                # = scripts/restore_drill.sh
```

It backs up the live stack, restores into `nexusai_restore_drill` and the `*_restore_drill`
collections, verifies, and drops the scratch copies (`KEEP=1` keeps them). It only reads the
live database. In Qdrant it creates one temporary snapshot per collection and deletes it again.
Run it after any change to the schema or the collections, and at least monthly.

### Drill record

**2026-12-21, development stack.** Postgres 16.16 at revision 0012, about 960 rows in 25 tables,
100 current document versions. Qdrant 1.12.4: `nexusai_documents_v2` 2,983 points,
`nexusai_documents` 2,984 points. The backup was 75 MB.

| Step | Result |
|---|---|
| Backup (dump + 2 snapshots + manifest) | 4 s |
| Checksums | ok |
| Restore into `nexusai_restore_drill`, `*_restore_drill` | done |
| Migration revision | ok |
| Row counts, 25 tables | ok |
| Points, both collections | ok |
| Current versions without points | 0 |
| Restore and verify | 6 s |
| Cleanup | scratch database and collections dropped; no snapshot left behind |

The failure paths were also exercised, and each behaved as intended:

- A restore aimed at the source database was refused.
- A restore aimed at an existing database was refused.
- A manifest with one table count altered failed with `users 999999 -> 16` and exit 1.
- An archive with one byte appended failed the checksum before anything was restored.

Restore time grows with data size. The dominant costs are `pg_restore` and Qdrant's snapshot
recovery, which rebuilds indexes. Re-measure at production volume before quoting a recovery
time.
