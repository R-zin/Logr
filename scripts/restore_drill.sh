#!/usr/bin/env bash
# Restore drill (monthly; docs/OPERATIONS.md): restore Logr's database from its
# backup into a temporary folder and prove the copy is usable. Exits non-zero
# if anything fails. The live database is never written.
#
#   scripts/restore_drill.sh --from compose     # on the server: the whole drill inside the Logr image
#   scripts/restore_drill.sh                    # where `litestream` and Logr are installed
#   scripts/restore_drill.sh --from FILE        # check an existing copy, e.g. a `logr backup` file
#
# Options (passed on to scripts/restore_check.py):
#   --max-age HOURS   fail if the newest successful sync in the copy is older (default 30)
#   --allow-empty     a new instance with no listings yet
#   --compare DB      also count rows in the live database (read-only)
#   --keep            keep the restored copy and print where it is
#
# Environment: LITESTREAM_CONFIG (default /etc/litestream.yml), LOGR_DB (the
# database path the replica belongs to, default /data/logr.db), LOGR_DRILL_PYTHON
# (default python3), LOGR_ENV_FILE (compose mode, default deploy/.env).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python="${LOGR_DRILL_PYTHON:-python3}"

usage() {
  echo "usage: scripts/restore_drill.sh [--from litestream|compose|FILE] [--max-age HOURS] [--allow-empty]"
  echo "                                [--compare DB] [--keep]"
  sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed -e '$d' -e 's/^# \{0,1\}//'
}

from=litestream
keep=""
check_args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --from) from="${2:?--from needs a value}"; shift 2 ;;
    --max-age) check_args+=(--max-age "${2:?--max-age needs a value}"); shift 2 ;;
    --compare) check_args+=(--compare "${2:?--compare needs a value}"); shift 2 ;;
    --allow-empty) check_args+=(--allow-empty); shift ;;
    --keep) keep=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [ "$from" = compose ]; then
  # Everything runs in a throwaway container of the litestream service: same
  # image (Logr, Python and Litestream), same bucket settings, and the live
  # database's volume, which the check only reads.
  cd "$here/.."
  exec docker compose --env-file "${LOGR_ENV_FILE:-deploy/.env}" run --rm --no-deps -T \
    --entrypoint /app/scripts/restore_drill.sh litestream \
    --from litestream --compare /data/logr.db ${check_args[@]+"${check_args[@]}"} ${keep:+--keep}
fi

work="$(mktemp -d "${TMPDIR:-/tmp}/logr-drill.XXXXXX")"
cleanup() {
  if [ -n "$keep" ]; then echo "Kept the restored copy: $work/logr.db"; else rm -rf "$work"; fi
}
trap cleanup EXIT
copy="$work/logr.db"

started=$(date +%s)
case "$from" in
  litestream)
    config="${LITESTREAM_CONFIG:-/etc/litestream.yml}"
    source_db="${LOGR_DB:-/data/logr.db}"
    echo "Restoring the latest backup of $source_db (config $config)..."
    if ! litestream restore -config "$config" -o "$copy" "$source_db"; then
      echo "FAIL: litestream restore failed"
      exit 1
    fi
    ;;
  *)
    if [ ! -f "$from" ]; then
      echo "FAIL: no such file: $from"
      exit 1
    fi
    echo "Copying $from..."
    # SQLite's backup API: a consistent copy even if something is writing to it
    if ! "$python" -c 'import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close()
src.close()' "$from" "$copy"; then
      echo "FAIL: could not copy $from"
      exit 1
    fi
    ;;
esac
echo "Restored in $(( $(date +%s) - started )) s: $(wc -c < "$copy" | tr -d ' ') bytes"

if "$python" "$here/restore_check.py" "$copy" ${check_args[@]+"${check_args[@]}"}; then
  echo "Restore drill passed."
else
  echo "Restore drill FAILED."
  exit 1
fi
