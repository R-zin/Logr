"""Checks a restored copy of Logr's database (the second half of
scripts/restore_drill.sh; see docs/OPERATIONS.md).

    python scripts/restore_check.py COPY.db [--max-age HOURS] [--allow-empty] [--compare LIVE.db]

Passes (exit 0) only if the copy is intact, holds data, is recent, and Logr
itself can open it and answer /api/health. Prints what it found either way.
It changes nothing but the copy (which Logr may migrate to the current schema).
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import warnings
from datetime import UTC, datetime
from pathlib import Path

# Tables whose row counts are worth a look; missing ones (older schemas) are skipped.
TABLES = ("hackathons", "sync_runs", "users", "sessions", "tracked", "saved_searches", "preferences",
          "notify_sent")


def _counts(db: sqlite3.Connection) -> dict[str, int]:
    have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES if t in have}


def _newest_sync(db: sqlite3.Connection) -> datetime | None:
    try:
        row = db.execute("SELECT MAX(finished_at) FROM sync_runs WHERE error IS NULL").fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    dt = datetime.fromisoformat(row[0].replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def check(path: Path, max_age_hours: float, allow_empty: bool, compare: Path | None) -> list[str]:
    """Print the findings; return the failures."""
    from logr import migrations

    failures: list[str] = []
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        integrity = db.execute("PRAGMA integrity_check").fetchall()
        ok = [r[0] for r in integrity] == ["ok"]
        print(f"integrity: {'ok' if ok else '; '.join(r[0] for r in integrity[:5])}")
        if not ok:
            return ["integrity check failed"]
        version = migrations.version(db)
        print(f"schema version: {version} (this Logr: {migrations.latest()})")
        if version > migrations.latest():
            failures.append(f"schema version {version} is newer than this Logr understands")
        counts = _counts(db)
        newest = _newest_sync(db)
    finally:
        db.close()

    live: dict[str, int] = {}
    if compare is not None:
        ldb = sqlite3.connect(f"file:{compare}?mode=ro", uri=True)
        try:
            live = _counts(ldb)
        finally:
            ldb.close()
    for table, n in counts.items():
        print(f"  {table:<15} {n:>8}" + (f"   (live: {live[table]})" if table in live else ""))
        if live.get(table) and not n:
            failures.append(f"{table} is empty in the copy but has {live[table]} rows in the live database")
    if not counts.get("hackathons") and not allow_empty:
        failures.append("no hackathons in the copy (pass --allow-empty for a new instance)")

    if newest is None:
        print("newest successful sync: none")
        if not allow_empty:
            failures.append("no successful sync recorded")
    else:
        age = (datetime.now(UTC) - newest).total_seconds() / 3600
        print(f"newest successful sync: {newest:%Y-%m-%d %H:%M} UTC ({age:.0f} hours ago)")
        if age > max_age_hours:
            failures.append(f"newest successful sync is {age:.0f} hours old (limit {max_age_hours:g}): "
                            "is replication still running?")

    if not failures:
        failures += _health(path)
    return failures


def _health(path: Path) -> list[str]:
    """Logr opens the copy and answers /api/health, as the web server would."""
    with warnings.catch_warnings():  # library deprecation notices would clutter the drill's report
        warnings.simplefilter("ignore")
        from fastapi.testclient import TestClient

    from logr import migrations
    from logr.api import create_app
    from logr.auth import AuthConfig

    with TestClient(create_app(path, auth=AuthConfig(mode="local"))) as client:
        r = client.get("/api/health")
    body = r.json()
    problems = ", ".join(body.get("problems") or [])
    print(f"health: {body.get('status')} (HTTP {r.status_code}){': ' + problems if problems else ''}")
    if r.status_code != 200 or not body.get("database", {}).get("ok"):
        return [f"/api/health answered {r.status_code} {body.get('status')}"]
    if body["database"].get("schema_version") != migrations.latest():
        return [f"schema version {body['database'].get('schema_version')} after opening, "
                f"expected {migrations.latest()}"]
    return []


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("db", type=Path, help="the restored copy")
    p.add_argument("--max-age", type=float, default=30, metavar="HOURS",
                   help="fail if the newest successful sync is older (default 30: syncs run every 6 h)")
    p.add_argument("--allow-empty", action="store_true", help="a new instance: no listings or syncs yet")
    p.add_argument("--compare", type=Path, metavar="LIVE_DB", help="also count rows in the live database")
    args = p.parse_args(argv)
    if not args.db.is_file() or args.db.stat().st_size == 0:
        print(f"FAIL: {args.db} is missing or empty")
        return 1
    try:
        failures = check(args.db, args.max_age, args.allow_empty, args.compare)
    except sqlite3.DatabaseError as exc:
        failures = [f"can't read the copy: {exc}"]
    for f in failures:
        print(f"FAIL: {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
