"""A user's data as a whole: export to JSON, import, delete; and database backups.

Export format (``FORMAT``/``VERSION`` below; documented in docs/API.md)::

    {"format": "logr-export", "version": 2, "schema_version": 7,
     "exported_at": "2026-12-03T10:00:00Z", "user_id": "github:1",
     "user": {"provider": "github", "login": "...", "name": "...", ...} | null,
     "tables": {"tracked": [{"uid": ..., "status": ..., ...}, ...], ...},
     "hackathons": [{"source": "manual", "source_id": ..., "title": ..., ...}, ...],
     "suggestions": [{"id": 3, "listing": {...}, "status": "approved", ...}, ...]}

Rows are the table's columns minus whose they are (``user_id``, ``scope_id``,
a note's ``author_id``, a to-do's ``assignee_id``: the importer's), the
autoincrement ``id`` and bookkeeping (``_NOT_EXPORTED``); row order is kept, so
history, checklists and notes import in order. Only the user's own board is
exported, not the workspaces they're in (``workspaces`` lists the user's
memberships, with what they muted there, to read). Not exported: the calendar-feed token
(a credential; import issues none, the user makes a new one) and notification
bookkeeping (``notify_*``: state, not the user's data).

Version 2 (Phase 9) has notes as rows (``tracked_notes``), the tracking
depth columns of ``tracked``, saved searches' ``alert`` and the hackathons muted
on the user's own board (``tracked_mutes``). A version-1 file (Phase 8) still imports: its
``tracked.notes`` text is split into entries as migration step 7 does
(``migrations.split_legacy_notes``).

``hackathons`` (Phase 8.4) are the ones the user added by hand, without
``owner``: an import gives them to the importing user, rebuilt from what
``logr add`` takes (``ListingFields``, checked the same way; a file whose
listing sets anything else, such as links or a credit, is refused), under a
new uid if theirs is taken, so a file can never claim someone else's listing;
tracking rows follow the new uid. A tracking row naming a listing added by
hand that isn't in the file is refused. ``not_interested`` (hidden listings)
keeps only listings that exist here and the importer may see. ``suggestions``
are for the user to see and aren't imported: they were decisions on this
server.

Phase 10 added two lists for the user to read, which import ignores (so the
format is still version 2): ``ingest_drafts`` (what extractions proposed) and
``api_tokens`` (personal access tokens by name and dates; never their hash or
prefix). Not exported: the forwarding address's token (a credential, like the
calendar feed's), the ids of emails already read and LLM usage records
(bookkeeping, like ``notify_*``).
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from logr import discovery, limits, manual, migrations, notify, suggestions
from logr.limits import MANUAL_MAX
from logr.manual import ListingFields
from logr.models import SHORT_TEXT, Hackathon, Source, owner_key
from logr.scopes import Scope, members_of
from logr.searches import PREF_KEYS
from logr.store import insert_listing
from logr.tracking import Note, Status, render_notes

FORMAT = "logr-export"
VERSION = 2
READS = (1, 2)  # versions import_user accepts

# What an export holds, in import order.
EXPORT_TABLES = ("tracked", "tracked_status_history", "tracked_team", "tracked_checklist", "tracked_notes",
                 "saved_searches", "preferences", "not_interested", "tracked_mutes")
_STATUS_COLUMNS = {"tracked": ("status",), "tracked_status_history": ("old_status", "new_status")}
# Columns an export row never carries: whose the row is (the importer's), ids, bookkeeping.
_NOT_EXPORTED = frozenset({"user_id", "scope_id", "id", "author_id", "assignee_id", "alert_sent_at"})
# Version 2's additions; a version-1 file has none of them, and has tracked.notes instead.
_V2_COLUMNS = {
    "tracked": frozenset({"demo_url", "deck_url", "submission_url", "placement", "prize_won", "payout_status",
                          "results_at", "archived_at", "deleted_at"}),
    "saved_searches": frozenset({"alert"}),
}
_V2_TABLES = frozenset({"tracked_notes", "tracked_mutes"})
_LINKS = ("demo_url", "deck_url", "submission_url")
_TIMES = {"tracked": ("results_at", "archived_at", "deleted_at"), "tracked_notes": ("created_at", "edited_at")}


class BadExport(ValueError):
    """The file isn't a Logr export this version can import, or the target has data."""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _columns(db: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})")]


def _row_columns(db: sqlite3.Connection, table: str) -> list[str]:
    """Columns an export row carries (all but ``_NOT_EXPORTED``)."""
    return [c for c in _columns(db, table) if c not in _NOT_EXPORTED]


def _owner(table: str, user_id: str) -> tuple[str, str]:
    """The column and value that make a row of ``table`` the user's own. A
    mute (Phase 9.3) is theirs on their own board: only they hear about it,
    so its scope says whose it is (an import adds ``user_id``)."""
    if table in migrations.SCOPE_TABLES or table == "tracked_mutes":
        return "scope_id", Scope.user(user_id).key
    return "user_id", user_id


def _order(db: sqlite3.Connection, table: str) -> str:
    return "id" if "id" in _columns(db, table) else "rowid"


# --- export ------------------------------------------------------------------


def export_user(db: sqlite3.Connection, user_id: str) -> dict[str, Any]:
    migrations.migrate(db)
    tables: dict[str, list[dict[str, Any]]] = {}
    for t in EXPORT_TABLES:
        cols = _row_columns(db, t)
        col, key = _owner(t, user_id)
        rows = db.execute(f"SELECT {', '.join(cols)} FROM {t} WHERE {col}=? ORDER BY {_order(db, t)}",
                          (key,)).fetchall()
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
            "email_addresses": emails, "hackathons": _own_listings(db, user_id),
            "suggestions": _suggestions(db, user_id), "workspaces": _memberships(db, user_id),
            "ingest_drafts": _drafts(db, user_id), "api_tokens": _token_names(db, user_id)}


def _drafts(db: sqlite3.Connection, user_id: str) -> list[dict[str, Any]]:
    """What extractions proposed to the user (Phase 10.1), for them to read; not
    imported (a draft is short-lived, and a confirmed one is a listing already).
    Without the input's hash: bookkeeping."""
    out = []
    for created_at, kind, url, status, saved_uid, draft in db.execute(
            "SELECT created_at, source_kind, source_url, status, saved_uid, draft FROM ingest_drafts"
            " WHERE user_id = ? ORDER BY id", (user_id,)):
        try:
            parsed = json.loads(draft)
        except ValueError:
            parsed = None
        out.append({"created_at": created_at, "source_kind": kind, "source_url": url, "status": status,
                     "saved_uid": saved_uid, "draft": parsed})
    return out


def _token_names(db: sqlite3.Connection, user_id: str) -> list[dict[str, Any]]:
    """The user's personal access tokens (Phase 10.2) by name and dates, for them
    to read; not imported. Never the hash or the prefix: no part of a credential
    goes into a file."""
    cols = ("name", "created_at", "last_used_at", "expires_at", "revoked_at")
    return [dict(zip(cols, tuple(r), strict=True)) for r in db.execute(
        f"SELECT {', '.join(cols)} FROM api_tokens WHERE user_id = ? ORDER BY id", (user_id,))]


def _memberships(db: sqlite3.Connection, user_id: str) -> list[dict[str, Any]]:
    """The workspaces the user is in (Phase 9.2), with the hackathons they muted
    on each board (9.3: a mute is theirs, not the workspace's), for them to
    read; not imported: a membership comes from an invite on that server."""
    muted: dict[str, list[str]] = {}
    for scope_id, uid in db.execute("SELECT scope_id, uid FROM tracked_mutes WHERE user_id = ? AND scope_id != ?"
                                    " ORDER BY scope_id, uid", (user_id, Scope.user(user_id).key)):
        muted.setdefault(scope_id, []).append(uid)
    return [{"name": name, "role": role, "joined_at": at, "muted": muted.get(Scope.workspace(wid).key, [])}
            for wid, name, role, at in db.execute(
                "SELECT w.id, w.name, m.role, m.joined_at FROM workspace_members m"
                " JOIN workspaces w ON w.id = m.workspace_id WHERE m.user_id = ? ORDER BY m.joined_at, w.id",
                (user_id,))]


def _own_listings(db: sqlite3.Connection, user_id: str) -> list[dict[str, Any]]:
    out = []
    for (data,) in db.execute("SELECT data FROM hackathons WHERE owner=? ORDER BY first_seen_at, rowid",
                              (owner_key(user_id),)):
        d = json.loads(data)
        d.pop("owner", None)
        out.append(d)
    return out


def _suggestions(db: sqlite3.Connection, user_id: str) -> list[dict[str, Any]]:
    """Without ``reviewed_by``: that's the admin's id, not the user's data."""
    return [{"id": s.id, "listing": s.listing.model_dump(mode="json"), "credit": s.credit, "status": s.status,
             "created_at": _iso(s.created_at), "reviewed_at": _iso(s.reviewed_at) if s.reviewed_at else None,
             "reason": s.reason, "uid": s.uid} for s in reversed(suggestions.mine(db, user_id))]


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


# --- import ------------------------------------------------------------------


def _allowed(db: sqlite3.Connection, table: str, version: int) -> set[str]:
    cols = set(_row_columns(db, table))
    if version == 1:
        cols -= _V2_COLUMNS.get(table, frozenset())
        if table == "tracked":
            cols.add("notes")
    return cols


def _validate(db: sqlite3.Connection, data: Any) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise BadExport("not a Logr export (no \"format\": \"logr-export\")")
    version = data.get("version")
    if version not in READS:
        raise BadExport(f"export format version {version!r} isn't supported (expected one of "
                        f"{', '.join(map(str, READS))})")
    tables = data.get("tables")
    if not isinstance(tables, dict):
        raise BadExport("\"tables\" must be an object")
    known = set(EXPORT_TABLES) - (_V2_TABLES if version == 1 else set())
    unknown = set(tables) - known
    if unknown:
        raise BadExport(f"unknown table(s): {', '.join(sorted(unknown))}")
    statuses = {s.value for s in Status}
    for t, rows in tables.items():
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise BadExport(f"{t}: expected a list of objects")
        allowed = _allowed(db, t, version)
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
            elif t == "not_interested":
                _check_hidden(i, r)
            elif t == "tracked":
                _check_tracked(i, r)
            elif t == "tracked_notes":
                _check_note(i, r)
            elif t == "saved_searches" and r.get("alert", "off") not in ("off", "instant", "daily", "weekly"):
                raise BadExport(f"saved_searches[{i}].alert: must be off, instant, daily or weekly")
            elif t == "tracked_mutes" and (not isinstance(r.get("uid"), str) or not r["uid"].strip()
                                           or len(r["uid"]) > 200):
                raise BadExport(f"tracked_mutes[{i}]: uid must be a listing's uid")
            for col in _TIMES.get(t, ()):
                if col in r or col == "created_at":
                    r[col] = _time(f"{t}[{i}].{col}", r.get(col), required=col == "created_at")
    if version == 1:
        tables = _notes_from_v1(tables)
    if len(tables.get("not_interested") or []) > limits.NOT_INTERESTED_MAX:
        raise BadExport(f"not_interested: at most {limits.NOT_INTERESTED_MAX} hidden listings")
    if len(tables.get("tracked_mutes") or []) > limits.MUTES_MAX:
        raise BadExport(f"tracked_mutes: at most {limits.MUTES_MAX} muted hackathons")
    _check_notes_total(tables.get("tracked_notes") or [])
    return tables


def _time(where: str, value: Any, *, required: bool) -> str | None:
    """A time as Logr writes it (``...Z``), or None if allowed."""
    if value is None and not required:
        return None
    try:
        if not isinstance(value, str):
            raise ValueError
        return discovery.iso_z(discovery.parse_when(value))
    except ValueError:
        raise BadExport(f"{where}: must be a time like 2026-12-01T10:00:00Z") from None


def _check_tracked(i: int, row: dict[str, Any]) -> None:
    """The tracking-depth columns (version 2) as the app would have set them:
    https links (people click them), short one-line text, a known payout state."""
    for col in _LINKS:
        v = row.get(col)
        if v is not None:
            try:
                if not isinstance(v, str):
                    raise ValueError("must be a link")
                row[col] = manual.check_url(v)
            except ValueError as e:
                raise BadExport(f"tracked[{i}].{col}: {e}") from None
    for col in ("placement", "prize_won"):
        v = row.get(col)
        if v is not None and (not isinstance(v, str) or len(v) > SHORT_TEXT or "\n" in v):
            raise BadExport(f"tracked[{i}].{col}: at most {SHORT_TEXT} characters on one line")
    if row.get("payout_status") not in (None, "pending", "paid"):
        raise BadExport(f"tracked[{i}].payout_status: must be pending, paid or empty")


def _check_note(i: int, row: dict[str, Any]) -> None:
    text = row.get("text")
    if not isinstance(text, str) or not text.strip() or not isinstance(row.get("uid"), str):
        raise BadExport(f"tracked_notes[{i}]: a note needs a uid and text")
    if len(text) > limits.NOTE_CHARS:
        raise BadExport(f"tracked_notes[{i}]: a note is at most {limits.NOTE_CHARS} characters")


def _notes_from_v1(tables: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """A version-1 file's ``tracked.notes`` texts as version 2's ``tracked_notes``
    rows, split as migration step 7 splits them (an entry without a timestamp
    gets the row's ``updated_at``)."""
    tracked, notes = [], []
    for r in tables.get("tracked") or []:
        r = dict(r)
        text = r.pop("notes", None) or ""
        if not isinstance(text, str):
            raise BadExport(f"tracked: notes of {r.get('uid')!r} must be text")
        for at, entry in migrations.split_legacy_notes(text):
            when = at or _time(f"tracked {r.get('uid')!r}.updated_at", r.get("updated_at"), required=True)
            notes.append({"uid": r.get("uid"), "text": entry, "created_at": when, "edited_at": None})
        tracked.append(r)
    return {**tables, "tracked": tracked, "tracked_notes": notes}


def _check_notes_total(rows: list[dict[str, Any]]) -> None:
    """Each hackathon's notes within ``limits.NOTES_TOTAL``, as ``append_note`` keeps them."""
    by_uid: dict[str, list[Note]] = {}
    for r in rows:
        by_uid.setdefault(r["uid"], []).append(Note(id=0, text=r["text"], author_id="",
                                                    created_at=discovery.parse_when(r["created_at"])))
    for uid, notes in by_uid.items():
        if len(render_notes(notes)) > limits.NOTES_TOTAL:
            raise BadExport(f"tracked_notes: the notes on {uid} are over {limits.NOTES_TOTAL} characters")


def _check_hidden(i: int, row: dict[str, Any]) -> None:
    """A hidden listing: a uid, and when (``logr not-interested`` shows it)."""
    uid, at = row.get("uid"), row.get("at")
    if not isinstance(uid, str) or not uid.strip() or len(uid) > 200:
        raise BadExport(f"not_interested[{i}]: uid must be a listing's uid")
    try:
        row["at"] = discovery.iso_z(discovery.parse_when(at)) if isinstance(at, str) else None
    except ValueError:
        row["at"] = None
    if row["at"] is None:
        raise BadExport(f"not_interested[{i}]: at must be a time like 2026-12-01T10:00:00Z")


# Keys of an exported listing added by hand besides ``ListingFields``: what it
# is (``owner`` must be empty: it's whoever imports the file).
_LISTING_KEYS = frozenset({"source", "source_id", "owner", "fetched_at"})
_SOURCE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _empty(field: str, value: Any) -> bool:
    """``value`` is what a listing added by hand has for this field: nothing."""
    return value is None or value == Hackathon.model_fields[field].get_default(call_default_factory=True)


def _validate_listings(data: dict[str, Any]) -> list[Hackathon]:
    """The file's listings added by hand, rebuilt from what ``logr add`` takes
    (``ListingFields``) and checked the same way. Every other field must be
    empty, as Logr exports it: a file anyone can edit could otherwise hold a
    ``javascript:`` link, a credit, or a public listing."""
    raw = data.get("hackathons", [])
    if not isinstance(raw, list) or not all(isinstance(r, dict) for r in raw):
        raise BadExport("\"hackathons\" must be a list of objects")
    if len(raw) > MANUAL_MAX:
        raise BadExport(f"at most {MANUAL_MAX} hackathons added by hand")
    typed = set(ListingFields.model_fields)
    out: list[Hackathon] = []
    for i, r in enumerate(raw):
        if r.get("source") != Source.MANUAL.value:
            raise BadExport(f"hackathons[{i}]: only hackathons added by hand can be imported")
        if r.get("owner") is not None:
            raise BadExport(f"hackathons[{i}]: owner can't be set: it's whoever imports the file")
        sid = r.get("source_id")
        if not isinstance(sid, str) or not _SOURCE_ID.fullmatch(sid):
            raise BadExport(f"hackathons[{i}].source_id: expected the id Logr gave it")
        for key, value in r.items():
            if key in typed or key in _LISTING_KEYS:
                continue
            if key not in Hackathon.model_fields:
                raise BadExport(f"hackathons[{i}]: unknown field {key!r}")
            if not _empty(key, value):
                raise BadExport(f"hackathons[{i}].{key}: a hackathon added by hand has only what"
                                " `logr add` takes, so this can't be imported")
        try:
            fields = ListingFields.model_validate({k: v for k, v in r.items() if k in typed})
        except ValidationError as exc:
            e = exc.errors()[0]
            raise BadExport(f"hackathons[{i}].{'.'.join(map(str, e['loc']))}: "
                            f"{e['msg'].removeprefix('Value error, ')}") from None
        h = fields.to_hackathon(Source.MANUAL, sid, owner="u:")
        if any(o.source_id == h.source_id for o in out):
            raise BadExport(f"hackathons[{i}]: {h.uid} is in the file twice")
        out.append(h)
    return out


_UID_TABLES = tuple(t for t in EXPORT_TABLES if t.startswith("tracked"))


def _check_manual_refs(tables: dict[str, list[dict[str, Any]]], listings: list[Hackathon]) -> None:
    """Tracking rows may name a listing added by hand only if it's in the file:
    an export never names someone else's, and an edited one mustn't."""
    own = {h.uid for h in listings}
    for t in _UID_TABLES:
        for i, r in enumerate(tables.get(t) or []):
            uid = str(r.get("uid") or "")
            if uid.startswith(f"{Source.MANUAL.value}:") and uid not in own:
                raise BadExport(f"{t}[{i}]: {uid} is a hackathon added by hand that isn't in this file")


def _restore_listings(db: sqlite3.Connection, listings: list[Hackathon], user_id: str) -> dict[str, str]:
    """Insert them as ``user_id``'s, in the caller's transaction; returns
    old uid -> new uid for those whose uid was taken (by anyone else)."""
    moved: dict[str, str] = {}
    now = _now_iso()
    for h in listings:
        mine = h.model_copy(update={"owner": owner_key(user_id)})
        if db.execute("SELECT 1 FROM hackathons WHERE uid=?", (h.uid,)).fetchone():
            mine = mine.model_copy(update={"source_id": manual.new_source_id()})
            moved[h.uid] = mine.uid
        insert_listing(db, Hackathon.model_validate(mine.model_dump()), now)
    return moved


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
    elif key in discovery.PREF_KEYS:  # the profile, and the last look at Discover
        try:
            row["value"] = discovery.validate_pref(key, value)
        except ValueError as e:
            raise BadExport(f"preferences[{i}]: {e}") from None
    elif key == "tz":
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise BadExport(f"preferences[{i}]: unknown timezone {value!r}") from None


def _visible_rows(db: sqlite3.Connection, rows: list[dict[str, Any]], user_id: str) -> list[dict[str, Any]]:
    """The rows naming a listing that exists here and ``user_id`` may see (a
    public one, or theirs): hiding anything else would only fill the table."""
    out = []
    for r in rows:
        row = db.execute("SELECT owner FROM hackathons WHERE uid = ?", (r["uid"],)).fetchone()
        if row is not None and row[0] in (None, owner_key(user_id)):
            out.append(r)
    return out


def _counts(db: sqlite3.Connection, user_id: str, tables: tuple[str, ...]) -> dict[str, int]:
    out = {}
    for t in tables:
        col, key = _owner(t, user_id)
        out[t] = db.execute(f"SELECT COUNT(*) FROM {t} WHERE {col}=?", (key,)).fetchone()[0]
    return out


def import_user(db: sqlite3.Connection, data: Any, user_id: str, *, replace: bool = False) -> dict[str, int]:
    """Load an export into ``user_id`` in one transaction; return rows per table.
    Refuses if the user already has data, unless ``replace`` (which deletes it
    first). The notification state is left alone, so reminders already sent for
    the same deadlines aren't sent again."""
    migrations.migrate(db)
    tables = _validate(db, data)
    listings = _validate_listings(data)
    _check_manual_refs(tables, listings)
    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        existing = {t: n for t, n in _counts(db, user_id, EXPORT_TABLES).items() if n}
        if manual.count(db, user_id):
            existing["hackathons added by hand"] = manual.count(db, user_id)
        if existing and not replace:
            raise BadExport(f"{user_id} already has data ({', '.join(f'{n} {t}' for t, n in existing.items())});"
                               " use replace to delete it first")
        for t in EXPORT_TABLES:
            col, key = _owner(t, user_id)
            db.execute(f"DELETE FROM {t} WHERE {col}=?", (key,))
        manual.purge(db, manual.owned_uids(db, user_id))
        moved = _restore_listings(db, listings, user_id)
        out: dict[str, int] = {}
        for t in EXPORT_TABLES:
            rows = [r | {"uid": moved[r["uid"]]} if "uid" in r and r["uid"] in moved else r
                    for r in tables.get(t) or []]
            if t == "not_interested":
                rows = _visible_rows(db, rows, user_id)
            col, key = _owner(t, user_id)
            for r in rows:
                cols = [col, *r]
                vals = [key, *r.values()]
                if t == "tracked_notes":
                    cols.append("author_id")
                    vals.append(user_id)
                if t == "tracked_mutes":
                    cols.append("user_id")
                    vals.append(user_id)
                if t == "tracked_team" and "name_key" not in r and "name" in r:
                    cols.append("name_key")
                    vals.append(str(r["name"]).strip().casefold())
                db.execute(f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
            out[t] = len(rows)
        out["hackathons"] = len(listings)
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
    """Delete every row of ``user_id`` (all of ``migrations.USER_TABLES``, their
    own board's ``SCOPE_TABLES`` rows and the ``users`` row) in one transaction;
    return rows deleted per table. Rows of ``migrations.USER_FORGOTTEN`` (the
    LLM usage records the monthly budget counts) stay without their ``user_id``.
    Invites the user created or used are kept for the admin's records, without
    the id. So are suggestions they reviewed as an
    admin. The hackathons they added by hand go, with everything keyed on them;
    community listings they suggested stay public, without their login.

    Workspaces (Phase 9) aren't theirs alone: they leave each one
    (``_leave_workspaces``), and where their id names them in a workspace's rows
    (``migrations.USER_REFS``: note author, assignee, ...) it's replaced."""
    migrations.migrate(db)
    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        credits = suggestions.forget_user(db, user_id)  # before their suggestions go
        listings = manual.purge(db, manual.owned_uids(db, user_id))
        workspaces = _leave_workspaces(db, user_id)
        own = Scope.user(user_id).key
        out = {t: db.execute(f"DELETE FROM {t} WHERE scope_id=?", (own,)).rowcount
               for t in migrations.SCOPE_TABLES}
        out |= {t: db.execute(f"UPDATE {t} SET user_id = NULL WHERE user_id=?" if t in migrations.USER_FORGOTTEN
                              else f"DELETE FROM {t} WHERE user_id=?", (user_id,)).rowcount
                for t in migrations.USER_TABLES}
        for table, col, gone in migrations.USER_REFS:
            db.execute(f"UPDATE {table} SET {col} = ? WHERE {col} = ?", (gone, user_id))
        out["hackathons"], out["credits_removed"], out["workspaces_deleted"] = listings, credits, workspaces
        out["users"] = db.execute("DELETE FROM users WHERE id=?", (user_id,)).rowcount
        db.execute("UPDATE invites SET used_by='(deleted)' WHERE used_by=?", (user_id,))
        db.execute("UPDATE invites SET created_by='(deleted)' WHERE created_by=?", (user_id,))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return out


def _leave_workspaces(db: sqlite3.Connection, user_id: str) -> int:
    """Take a deleted account out of its workspaces, in the caller's
    transaction; return how many workspaces were deleted. One left with nobody
    goes with everything in it. One left without an owner gets one: the
    remaining member with the highest role who joined first (an owner can't
    leave without handing over, §4; deleting the account mustn't strand the rest)."""
    ids = [r[0] for r in db.execute("SELECT workspace_id FROM workspace_members WHERE user_id = ?", (user_id,))]
    db.execute("DELETE FROM workspace_members WHERE user_id = ?", (user_id,))
    deleted = 0
    for wid in ids:
        left = members_of(db, wid)  # highest role first, then by when they joined
        if not left:
            delete_workspace(db, wid)
            deleted += 1
        elif all(role != "owner" for _, role in left):
            db.execute("UPDATE workspace_members SET role = 'owner' WHERE workspace_id = ? AND user_id = ?",
                       (wid, left[0][0]))
    return deleted


def delete_workspace(db: sqlite3.Connection, workspace_id: int) -> None:
    """Delete a workspace and everything in it, in the caller's transaction:
    its tracking (``migrations.SCOPE_TABLES`` and members' mutes), listings
    added by hand to it, members, invites, activity and the workspace itself."""
    key = Scope.workspace(workspace_id).key
    for t in (*migrations.SCOPE_TABLES, "tracked_mutes"):
        db.execute(f"DELETE FROM {t} WHERE scope_id = ?", (key,))
    manual.purge(db, [r[0] for r in db.execute("SELECT uid FROM hackathons WHERE owner = ?", (key,))])
    for t in ("workspace_members", "workspace_invites", "workspace_events"):
        db.execute(f"DELETE FROM {t} WHERE workspace_id = ?", (workspace_id,))
    db.execute("DELETE FROM workspaces WHERE id = ?", (workspace_id,))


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
