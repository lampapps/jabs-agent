#!/usr/bin/env bash
# Example pre_backup command: dump the Immich PostgreSQL database (gzipped).
#
# Usage: immich-db-dump.sh [CONTAINER [DEST_DIR [IMMICH_URL]]]      (default container: immich_postgres)
#
# DEST_DIR defaults to the hook's `dir` (JABS_HOOK_DIR). Without either the dump goes to stdout, for the hook's
# `output` file. With one, the dump is written to DEST_DIR as
# immich-db-backup-YYYYMMDDTHHMMSS-vIMMICH-pgPG.sql.gz, the name Immich's restore page expects (it reads the versions
# from it); set the hook's `dir` (it makes the folder writable in the job's sandbox), or list DEST_DIR under
# `writable`. IMMICH_URL (default http://localhost:2283) is asked for the Immich version. The file is written under a
# temporary name and renamed when complete, so a failed dump leaves nothing behind. The dump holds the whole
# database, so it is private (mode 0600) and only its owner can read it.
#
# The database user comes from the running container, so no password is needed here. The hook runs as root (or the
# job's `user`, which then needs access to docker). To restore, gunzip the dump and feed it to psql in a fresh, empty
# database container, as Immich's documentation describes.

set -uo pipefail
umask 077

CONTAINER=${1:-immich_postgres}
DEST_DIR=${2:-${JABS_HOOK_DIR:-}}
IMMICH_URL=${3:-http://localhost:2283}

command -v docker > /dev/null 2>&1 || { echo "docker is not installed" >&2; exit 1; }
[[ $(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2> /dev/null) == true ]] \
    || { echo "container $CONTAINER is not running (or docker is not usable by this user)" >&2; exit 1; }

DB_USER=$(docker exec "$CONTAINER" printenv POSTGRES_USER)
[[ -n $DB_USER ]] || { echo "could not read POSTGRES_USER from $CONTAINER" >&2; exit 1; }

dump() { docker exec "$CONTAINER" pg_dumpall --clean --if-exists --username="$DB_USER" | gzip; }

if [[ -z $DEST_DIR ]]; then
    dump
    exit
fi

[[ -d $DEST_DIR ]] || mkdir -p "$DEST_DIR" || { echo "cannot create $DEST_DIR" >&2; exit 1; }
VERSION_JSON=$(curl -fsS --max-time 10 "$IMMICH_URL/api/server/version") \
    || { echo "could not read the Immich version from $IMMICH_URL" >&2; exit 1; }
IMMICH_VER=$(sed -E 's/.*"major":([0-9]+).*"minor":([0-9]+).*"patch":([0-9]+).*/\1.\2.\3/' <<< "$VERSION_JSON")
[[ $IMMICH_VER =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "unexpected version reply: $VERSION_JSON" >&2; exit 1; }
PG_VER=$(docker exec "$CONTAINER" postgres --version | grep -oE '[0-9]+\.[0-9]+' | head -1)
[[ -n $PG_VER ]] || { echo "could not read the PostgreSQL version from $CONTAINER" >&2; exit 1; }

PARTIAL=$(mktemp "$DEST_DIR/.immich-db-dump.XXXXXX") || { echo "cannot write to $DEST_DIR" >&2; exit 1; }
trap 'rm -f -- "$PARTIAL"' EXIT
# pipefail makes a failing pg_dumpall fail the script, so a broken dump never becomes a backup file.
dump > "$PARTIAL" || { echo "pg_dumpall failed" >&2; exit 1; }
FINAL="$DEST_DIR/immich-db-backup-$(date +%Y%m%dT%H%M%S)-v$IMMICH_VER-pg$PG_VER.sql.gz"
chmod 600 "$PARTIAL" && mv -- "$PARTIAL" "$FINAL" && echo "wrote ${FINAL##*/}"
