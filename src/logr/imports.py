"""Hackathons the user adds by hand (pasted posts, links), waiting for review.

An import is a *candidate*: what the extractor read, plus its warnings. Nothing
reaches the hackathon list until the user confirms it, optionally after editing
fields. Confirming either saves a new listing (source linkedin / web / manual)
or, with ``attach_to``, adds the dates to a listing that already exists, e.g. a
Hack2skill event whose dates are only on its (login-walled) page.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from logr.extract import Candidate
from logr.models import DATE_FIELDS, Hackathon, utcnow
from logr.sources import CONNECTORS
from logr.store import Store
from logr.tracking import Status, Tracker

LOCAL_USER = "local"
HOURLY_LIMIT = 30  # AI extractions per user per hour (each one costs money)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS imports (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT NOT NULL DEFAULT 'local',
    created_at TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',   -- pending | saved | discarded
    used_ai    INTEGER NOT NULL DEFAULT 0,
    source_url TEXT,
    candidate  TEXT NOT NULL,                     -- Candidate.to_json()
    saved_uid  TEXT
);
CREATE INDEX IF NOT EXISTS ix_imports_user ON imports(user_id, status, created_at);
"""

# Fields a user may change while reviewing.
EDITABLE = {"title", "url", "organizer", "mode", "location", "prize", "themes",
            "team_size_min", "team_size_max", *DATE_FIELDS}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class Import:
    id: int
    created_at: datetime
    status: str
    source_url: str | None
    candidate: Candidate
    saved_uid: str | None


class ImportProblem(Exception):
    """User-facing problem confirming an import."""


class Imports:
    def __init__(self, db: sqlite3.Connection, user_id: str = LOCAL_USER) -> None:
        self.db = db
        self.user_id = user_id
        self.db.executescript(_SCHEMA)

    def ai_calls_last_hour(self, now: datetime | None = None) -> int:
        since = _iso((now or utcnow()) - timedelta(hours=1))
        return self.db.execute(
            "SELECT COUNT(*) FROM imports WHERE user_id=? AND used_ai=1 AND created_at>=?",
            (self.user_id, since)).fetchone()[0]

    def add(self, cand: Candidate, *, used_ai: bool, now: datetime | None = None) -> Import:
        now = now or utcnow()
        with self.db:
            cur = self.db.execute(
                "INSERT INTO imports (user_id, created_at, used_ai, source_url, candidate) VALUES (?,?,?,?,?)",
                (self.user_id, _iso(now), int(used_ai), cand.hackathon.url or None, json.dumps(cand.to_json())))
        return self.get(int(cur.lastrowid))  # type: ignore[return-value]

    def get(self, import_id: int) -> Import | None:
        r = self.db.execute(
            "SELECT id, created_at, status, source_url, candidate, saved_uid FROM imports WHERE id=? AND user_id=?",
            (import_id, self.user_id)).fetchone()
        if not r:
            return None
        return Import(r[0], datetime.fromisoformat(r[1].replace("Z", "+00:00")), r[2], r[3],
                      Candidate.from_json(json.loads(r[4])), r[5])

    def list(self, status: str | None = "pending") -> list[Import]:
        sql = "SELECT id FROM imports WHERE user_id=?"
        args: list[Any] = [self.user_id]
        if status:
            sql += " AND status=?"
            args.append(status)
        return [self.get(r[0]) for r in self.db.execute(sql + " ORDER BY id DESC", args)]  # type: ignore[misc]

    def discard(self, import_id: int) -> bool:
        with self.db:
            cur = self.db.execute("UPDATE imports SET status='discarded' WHERE id=? AND user_id=? AND status='pending'",
                                  (import_id, self.user_id))
        return cur.rowcount > 0

    def confirm(self, store: Store, import_id: int, *, edits: dict[str, Any] | None = None,
                track: Status | None = None, attach_to: str | None = None) -> str:
        """Save the (edited) candidate. Returns the uid of the saved or updated listing."""
        imp = self.get(import_id)
        if imp is None:
            raise KeyError(import_id)
        if imp.status != "pending":
            raise ImportProblem(f"import #{import_id} was already {imp.status}")
        h = apply_edits(imp.candidate.hackathon, edits or {})
        if attach_to:
            uid = self._attach(store, h, attach_to)
        else:
            if not h.url:
                raise ImportProblem("add a link before saving, so you can find the hackathon again")
            store.upsert_many([h])
            uid = h.uid
        if track is not None:
            Tracker(store.db, self.user_id).track(uid, track)
        with self.db:
            self.db.execute("UPDATE imports SET status='saved', saved_uid=? WHERE id=?", (uid, import_id))
        return uid

    def _attach(self, store: Store, extracted: Hackathon, uid: str) -> str:
        """Overlay the extracted dates/rounds on an existing synced listing, via the
        enrichment cache so every later sync keeps applying them."""
        target = store.get(uid)
        if target is None:
            raise ImportProblem(f"no hackathon {uid}")
        conn = CONNECTORS.get(target.source)
        if conn is not None and conn.can_enrich:
            raise ImportProblem(f"{target.source} listings get their dates from the source on every sync, "
                               "so added dates would be overwritten; nothing to attach")
        patch: dict[str, Any] = {f: getattr(extracted, f).isoformat() for f in DATE_FIELDS if getattr(extracted, f)}
        if extracted.rounds:
            patch["rounds"] = [r.model_dump(mode="json") for r in extracted.rounds]
        if not patch:
            raise ImportProblem("the text has no dates to add")
        prev = store.get_enrichment(uid)
        merged = {**(prev.patch or {}), **patch} if prev else patch
        store.save_enrichment(uid, merged)
        updated = target.with_patch(merged)
        # with_patch marks supplied dates exact; keep the extractor's "no time given" flags.
        approx = sorted(set(updated.approx_fields) | {f for f in extracted.approx_fields if f in patch},
                        key=list(DATE_FIELDS).index)
        store.upsert_many([updated.model_copy(update={"approx_fields": approx})])
        return uid


def apply_edits(h: Hackathon, edits: dict[str, Any]) -> Hackathon:
    unknown = set(edits) - EDITABLE
    if unknown:
        raise ImportProblem(f"can't edit: {', '.join(sorted(unknown))}")
    data = h.model_dump(mode="json")
    for k, v in edits.items():
        data[k] = v
        if k in DATE_FIELDS:  # a date the user typed or confirmed is no longer approximate
            data["approx_fields"] = [f for f in data.get("approx_fields", []) if f != k]
    try:
        return Hackathon.model_validate(data)
    except ValueError as exc:
        raise ImportProblem(f"invalid value: {exc.errors()[0]['msg'] if hasattr(exc, 'errors') else exc}") from None
