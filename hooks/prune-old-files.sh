#!/usr/bin/env bash
# Example post_backup command: keep only the newest KEEP files in DIR whose names match PATTERN, delete the rest.
#
# Usage: prune-old-files.sh [DIR] PATTERN KEEP    e.g. prune-old-files.sh /mnt/nas1/immich/db-dump 'immich-db-*.sql.gz' 14
#
# DIR defaults to the hook's `dir` (JABS_HOOK_DIR) when only PATTERN and KEEP are given.
#
# Only regular files directly in DIR are considered, newest first by modification time. Nothing is deleted unless the
# job succeeded (JABS_RESULT=ok), so a run of failures never costs you the good copies. DIR must be writable in the
# job's sandbox: use a hook's `dir` (or `writable`) folder, which is added to the job's writable directories.

set -uo pipefail

if [[ $# -eq 2 ]]; then
    set -- "${JABS_HOOK_DIR:-}" "$@"
fi
[[ $# -eq 3 && -n $1 ]] || { echo "usage: ${0##*/} [DIR] PATTERN KEEP (DIR defaults to JABS_HOOK_DIR)" >&2; exit 2; }
DIR=$1 PATTERN=$2 KEEP=$3

[[ $KEEP =~ ^[0-9]+$ && $KEEP -ge 1 ]] || { echo "KEEP must be a whole number of at least 1" >&2; exit 2; }
[[ $PATTERN != */* ]] || { echo "PATTERN must be a file name pattern, not a path" >&2; exit 2; }
[[ -d $DIR ]] || { echo "$DIR is not a directory" >&2; exit 1; }

if [[ ${JABS_RESULT:-ok} != ok ]]; then
    echo "job result is ${JABS_RESULT}; not deleting anything"
    exit 0
fi

failed=0
while IFS= read -r -d '' file; do
    if rm -f -- "$file"; then
        echo "deleted ${file##*/}"
    else
        echo "could not delete $file" >&2
        failed=1
    fi
done < <(find "$DIR" -maxdepth 1 -type f -name "$PATTERN" -printf '%T@ %p\0' | sort -z -rn | tail -z -n "+$((KEEP + 1))" | cut -z -d' ' -f2-)

exit "$failed"
