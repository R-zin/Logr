"""A user's data as a whole: export to JSON, import, delete; and database backups.

Export format (``FORMAT``/``VERSION`` below; documented in docs/API.md)::

    {"format": "logr-export", "version": 1, "schema_version": 1,
     "exported_at": "2026-12-03T10:00:00Z", "user_id": "github:1",
     "user": {"provider": "github", "login": "...", "name": "...", ...} | null,
     "tables": {"tracked": [{"uid": ..., "status": ..., ...}, ...], ...}}

Rows are the table's columns minus ``user_id`` and autoincrement ``id`` (row
order is kept, so history and checklists import in order). Not exported: the
calendar-feed token (a credential; import issues none, the user makes a new
one) and notification bookkeeping (``notify_*``: state, not the user's data).
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from logr import limits, migrations, notify
from logr.searches import PREF_KEYS
from logr.tracking import Status

FORMAT = "logr-export"
VERSION = 1

# What an export holds, in import order.
EXPORT_TABLES = ("tracked", "tracked_status_history", "tracked_team", "tracked_checklist",
                 "saved_searches", "preferences")
_STATUS_COLUMNS = {"tracked": ("status",), "tracked_status_history": ("old_status", "new_status")}


class BadExport(ValueError):
    """The file isn't a Logr export this version can import, or the target has data."""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _columns(db: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})")]


def _row_columns(db: sqlite3.Connection, table: str) -> list[str]:
    """Columns an export row carries: all but user_id and an autoincrement id."""
    return [c for c in _columns(db, table) if c not in ("user_id", "id")]


def _order(db: sqlite3.Connection, table: str) -> str:
    return "id" if "id" in _columns(db, table) else "rowid"


# --- export ------------------------------------------------------------------


def export_user(db: sqlite3.Connection, user_id: str) -> dict[str, Any]:
    migrations.migrate(db)
    tables: dict[str, list[dict[str, Any]]] = {}
    for t in EXPORT_TABLES:
        cols = _row_columns(db, t)
        rows = db.execute(f"SELECT {', '.join(cols)} FROM {t} WHERE user_id=? ORDER BY {_order(db, t)}",
                          (user_id,)).fetchall()
        tables[t] = [dict(zip(cols, tuple(r), strict=True)) for r in rows]
    prof = db.execute("SELECT provider, login, name, avatar_url, created_at FROM users WHERE id=?",
                      (user_id,)).fetchone()
    user = dict(zip(("provider", "login", "name", "avatar_url", "created_at"), tuple(prof), strict=True)) \
        if prof else None
    # For the user to see, not imported: an address is confirmed again on the new server.
    emails = [dict(zip(("address", "confirmed_at", "bounced_at"), tuple(r), strict=True)) for r in db.execute(
        "SELECT address, confirmed_at, bounced_at FROM email_addresses WHERE user_id=? ORDER BY address", (user_id,))]
    return {"format": FORMAT, "version": VERSION, "schema_version": migrations.version(db),
            "exported_at": _now_iso(), "user_id": user_id, "user": user, "tables": tables,
            "email_addresses": emails}


# --- import ------------------------------------------------------------------


def _validate(db: sqlite3.Connection, data: Any) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise BadExport("not a Logr export (no \"format\": \"logr-export\")")
    if data.get("version") != VERSION:
        raise BadExport(f"export format version {data.get('version')!r} isn't supported (expected {VERSION})")
    tables = data.get("tables")
    if not isinstance(tables, dict):
        raise BadExport("\"tables\" must be an object")
    unknown = set(tables) - set(EXPORT_TABLES)
    if unknown:
        raise BadExport(f"unknown table(s): {', '.join(sorted(unknown))}")
    statuses = {s.value for s in Status}
    for t, rows in tables.items():
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise BadExport(f"{t}: expected a list of objects")
        allowed = set(_row_columns(db, t))
        for i, r in enumerate(rows):
            extra = set(r) - allowed
            if extra:
                raise BadExport(f"{t}[{i}]: unknown column(s) {', '.join(sorted(extra))}")
            for col in _STATUS_COLUMNS.get(t, ()):
                v = r.get(col)
                if v is not None and v not in statuses:
                    raise BadExport(f"{t}[{i}].{col}: unknown status {v!r}")
            if t == "preferences":
                _check_pref(i, r)
    return tables


def _check_pref(i: int, row: dict[str, Any]) -> None:
    """A preference must be one Logr knows, with a value the CLI or dashboard
    would have accepted: an export is a file anyone can edit, and some values
    are where the server sends messages."""
    key, value = row.get("key"), row.get("value")
    if key not in PREF_KEYS:
        raise BadExport(f"preferences[{i}]: unknown preference {key!r}")
    if not isinstance(value, str):
        raise BadExport(f"preferences[{i}]: {key} must be text")
    try:
        limits.check_text(key, value, limits.PREF_CHARS)
    except limits.LimitReached as e:
        raise BadExport(f"preferences[{i}]: {e}") from None
    if key in notify.VALIDATED_PREF_KEYS:
        try:
            row["value"] = notify.validate_pref(key, value)
        except ValueError as e:
            raise BadExport(f"preferences[{i}]: {e}") from None
    elif key == "tz":
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise BadExport(f"preferences[{i}]: unknown timezone {value!r}") from None


def _counts(db: sqlite3.Connection, user_id: str, tables: tuple[str, ...]) -> dict[str, int]:
    return {t: db.execute(f"SELECT COUNT(*) FROM {t} WHERE user_id=?", (user_id,)).fetchone()[0] for t in tables}


def import_user(db: sqlite3.Connection, data: Any, user_id: str, *, replace: bool = False) -> dict[str, int]:
    """Load an export into ``user_id`` in one transaction; return rows per table.
    Refuses if the user already has data, unless ``replace`` (which deletes it
    first). The notification state is left alone, so reminders already sent for
    the same deadlines aren't sent again."""
    migrations.migrate(db)
    tables = _validate(db, data)
    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        existing = {t: n for t, n in _counts(db, user_id, EXPORT_TABLES).items() if n}
        if existing and not replace:
            raise BadExport(f"{user_id} already has data ({', '.join(f'{n} {t}' for t, n in existing.items())});"
                               " use replace to delete it first")
        for t in EXPORT_TABLES:
            db.execute(f"DELETE FROM {t} WHERE user_id=?", (user_id,))
        out: dict[str, int] = {}
        for t in EXPORT_TABLES:
            rows = tables.get(t) or []
            for r in rows:
                cols = ["user_id", *r]
                vals = [user_id, *r.values()]
                if t == "tracked_team" and "name_key" not in r and "name" in r:
                    cols.append("name_key")
                    vals.append(str(r["name"]).strip().casefold())
                db.execute(f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
            out[t] = len(rows)
        db.commit()
    except sqlite3.IntegrityError as exc:
        db.rollback()
        raise BadExport(f"the export's rows conflict with each other: {exc}") from None
    except BaseException:
        db.rollback()
        raise
    return out


# --- delete ------------------------------------------------------------------


def delete_user(db: sqlite3.Connection, user_id: str) -> dict[str, int]:
    """Delete every row of ``user_id`` (all of ``migrations.USER_TABLES`` and the
    ``users`` row) in one transaction; return rows deleted per table. Invites
    the user created or used are kept for the admin's records, without the id."""
    migrations.migrate(db)
    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        out = {t: db.execute(f"DELETE FROM {t} WHERE user_id=?", (user_id,)).rowcount
               for t in migrations.USER_TABLES}
        out["users"] = db.execute("DELETE FROM users WHERE id=?", (user_id,)).rowcount
        db.execute("UPDATE invites SET used_by='(deleted)' WHERE used_by=?", (user_id,))
        db.execute("UPDATE invites SET created_by='(deleted)' WHERE created_by=?", (user_id,))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return out


# --- backup ------------------------------------------------------------------


def default_backup_path(db_path: Path, now: datetime | None = None) -> Path:
    now = now or datetime.now(UTC)
    return db_path.parent / "backups" / f"{db_path.stem}-{now:%Y%m%d-%H%M%S}.db"


def backup(db: sqlite3.Connection, dest: Path) -> Path:
    """A consistent copy of the whole database (``VACUUM INTO``: safe while the
    web server and syncs are writing), checked with ``integrity_check``.
    Refuses to overwrite an existing file. Restore = stop Logr, copy it back."""
    dest = Path(dest)
    if dest.exists():
        raise FileExistsError(f"{dest} already exists")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if db.in_transaction:
        db.commit()
    db.execute("VACUUM INTO ?", (str(dest),))
    check = sqlite3.connect(dest)
    try:
        ok = check.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        check.close()
    if ok != "ok":
        raise RuntimeError(f"backup {dest} failed its integrity check: {ok}")
    return dest
