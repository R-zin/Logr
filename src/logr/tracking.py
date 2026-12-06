"""Personal tracking: which hackathons you're doing, where you are in each, and
what you still have to do.

CONTRACT (Phase 3). Signatures and semantics here are fixed; other modules
(cli.py) are written against them.

Storage lives in the same SQLite file as the listings (pass ``Store.db``). Every
row belongs to a scope (``logr.scopes``, Phase 9): one user's own board or a
shared workspace, in a ``scope_id`` column. A ``Tracker`` works on one scope;
who may use which scope is decided before, by ``scopes.scope_for``.

A tracked hackathon is referenced by its listing ``uid`` (e.g. ``unstop:1794479``).
Tracking survives the listing being delisted or closing.

Phase 9.4 (tracking depth): submission links and the outcome (``update``);
archiving (``archive``, ``archive_finished``): an archived hackathon is still
tracked, but left out of the active list, deadline reminders and the calendar
feed; and a trash: ``untrack`` moves a hackathon there for ``TRASH_DAYS``
(``restore`` undoes it, tracking it again restores it, ``retention.prune``
deletes it after that). A row in the trash is as good as untracked everywhere
except ``trash``, ``in_trash``, ``restore`` and ``purge``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from logr import limits, manual, migrations, scopes
from logr.manual import check_url
from logr.models import SHORT_TEXT, Deadline, Hackathon, RoundKind, to_utc, utcnow
from logr.scopes import Forbidden, Role, Scope

LOCAL_USER = "local"
TRASH_DAYS = 30  # an untracked hackathon stays in the trash this long (retention.prune empties it)


def _iso(dt: datetime) -> str:
    """UTC ISO-8601 with a 'Z' suffix (same form as ``logr.store``)."""
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _iso_opt(dt: datetime | None) -> str | None:
    return _iso(dt) if dt is not None else None


def _dt(s: str) -> datetime:
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)


def _dt_opt(s: str | None) -> datetime | None:
    return _dt(s) if s else None


def _aware_utc(dt: datetime | None, what: str) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError(f"{what} must be timezone-aware")
    return to_utc(dt, what)


class Status(StrEnum):
    """Pipeline, in order. Any status can be set from any other (people fix
    mistakes); every change is recorded in the history.

    Phase 9.4: events that review applications (MLH, ETHGlobal, many on
    Devfolio) go interested → applied → waitlisted or accepted, or rejected;
    accepted is as good as registered from there on."""

    INTERESTED = "interested"
    APPLIED = "applied"
    WAITLISTED = "waitlisted"
    ACCEPTED = "accepted"
    REGISTERED = "registered"
    TEAM_FORMED = "team_formed"
    SUBMITTED = "submitted"
    SHORTLISTED = "shortlisted"
    WON = "won"
    LOST = "lost"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"


PIPELINE: tuple[Status, ...] = tuple(Status)
TERMINAL: frozenset[Status] = frozenset({Status.WON, Status.LOST, Status.REJECTED, Status.WITHDRAWN})
# You're going to the event, so its start is something you must act on. Not
# "submitted": an idea-round submission doesn't mean you'll be in the finale.
ATTENDING: frozenset[Status] = frozenset({Status.ACCEPTED, Status.REGISTERED, Status.TEAM_FORMED,
                                          Status.SHORTLISTED})
# You applied and wait to hear: the registration cutoff is behind you, the event not yet yours.
APPLYING: frozenset[Status] = frozenset({Status.APPLIED, Status.WAITLISTED})
# You made and handed in something: what a portfolio lists (``logr.portfolio``).
PARTICIPATED: frozenset[Status] = frozenset({Status.SUBMITTED, Status.SHORTLISTED, Status.WON, Status.LOST})

# What ``Tracker.update`` sets (Phase 9.4), and the payout states.
LINK_FIELDS = ("demo_url", "deck_url", "submission_url")
OUTCOME_FIELDS = ("placement", "prize_won", "payout_status", "results_at")
PAYOUT_STATES = ("pending", "paid")


@dataclass
class ChecklistItem:
    id: int  # stable per item, unique within the database
    text: str
    done: bool = False
    due_at: datetime | None = None  # tz-aware UTC
    assignee_id: str | None = None  # Phase 9.2: a workspace member it's for; None = everyone


@dataclass
class StatusChange:
    old: Status | None  # None for the initial "track"
    new: Status
    changed_at: datetime  # tz-aware UTC
    note: str | None = None


@dataclass
class Note:
    """One entry of a tracked hackathon's notes (Phase 9: they were one text)."""

    id: int  # unique within the database
    text: str  # may span lines
    created_at: datetime  # tz-aware UTC
    author_id: str  # who wrote it; migrations.USER_GONE once their account is deleted
    edited_at: datetime | None = None


def render_notes(notes: Sequence[Note]) -> str:
    """The notes as the one text ``Tracked.notes`` has always been: a
    ``[YYYY-MM-DD HH:MM UTC] text`` line per entry (``migrations.split_legacy_notes``
    reads it back)."""
    return "\n".join(f"[{n.created_at:%Y-%m-%d %H:%M} UTC] {n.text}" for n in notes)


@dataclass
class Tracked:
    uid: str
    status: Status
    added_at: datetime  # tz-aware UTC
    updated_at: datetime  # tz-aware UTC; bumped by every mutation below
    repo_url: str | None = None
    team: list[str] = field(default_factory=list)  # in insertion order, no duplicates (case-insensitive)
    checklist: list[ChecklistItem] = field(default_factory=list)  # in insertion order
    note_entries: list[Note] = field(default_factory=list)  # oldest first
    # Phase 9.4: submission links (https only), the outcome, housekeeping
    demo_url: str | None = None
    deck_url: str | None = None
    submission_url: str | None = None
    placement: str | None = None  # e.g. "2nd place" or "Best use of AI"
    prize_won: str | None = None  # e.g. "$500" or "a Raspberry Pi each"
    payout_status: str | None = None  # None, "pending" or "paid"
    results_at: datetime | None = None  # when the results came out (tz-aware UTC)
    archived_at: datetime | None = None  # put away: out of the active list, reminders and the feed
    deleted_at: datetime | None = None  # in the trash since (``Tracker.untrack``)

    @property
    def notes(self) -> str:
        """All notes as one text (what the API's ``notes`` field shows)."""
        return render_notes(self.note_entries)

    @property
    def is_active(self) -> bool:
        return self.status not in TERMINAL


# One tracked row, with its notes as JSON (one statement for both: the tracked
# list has a statement budget, docs/PLAN.md §6).
_DEPTH = ("demo_url", "deck_url", "submission_url", "placement", "prize_won", "payout_status",
          "results_at", "archived_at", "deleted_at")
_ROW = ("SELECT uid, status, added_at, updated_at, repo_url,"
        " (SELECT json_group_array(json_array(n.id, n.text, n.created_at, n.author_id, n.edited_at))"
        "  FROM tracked_notes n WHERE n.scope_id = tracked.scope_id AND n.uid = tracked.uid),"
        f" {', '.join(_DEPTH)}"
        " FROM tracked")
_LIVE = "deleted_at IS NULL"  # not in the trash
_NEWEST_TRASH = "ORDER BY deleted_at DESC, rowid DESC"  # most recently untracked first
_TIMES = frozenset({"results_at", "archived_at", "deleted_at"})


def _notes_of(blob: str | None) -> list[Note]:
    items = sorted(json.loads(blob or "[]"), key=lambda x: x[0])
    return [Note(id=int(i), text=text, created_at=_dt(at), author_id=author, edited_at=_dt_opt(edited))
            for i, text, at, author, edited in items]


def delete_rows(db: sqlite3.Connection, scope_id: str, uid: str) -> int:
    """Delete one tracked hackathon of one scope and everything attached, in the
    caller's transaction (``Tracker.purge``, ``retention.prune``). Returns 1 if
    the tracked row was there. A listing added by hand that this workspace
    owns goes with it (``logr.manual``: it was the workspace's alone)."""
    n = db.execute("DELETE FROM tracked WHERE scope_id=? AND uid=?", (scope_id, uid)).rowcount
    for table in ("tracked_status_history", "tracked_team", "tracked_checklist", "tracked_notes", "tracked_mutes"):
        db.execute(f"DELETE FROM {table} WHERE scope_id=? AND uid=?", (scope_id, uid))
    if n and scope_id.startswith("w:") and db.execute(
            "SELECT 1 FROM hackathons WHERE uid=? AND owner=?", (uid, scope_id)).fetchone() is not None:
        manual.purge(db, [uid])
    return n


def _one_line(value: Any, what: str) -> str | None:
    """Short text someone typed (a placement, a prize): one line, spaces
    collapsed, at most ``SHORT_TEXT`` characters; empty clears it."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text")
    value = " ".join(value.split())
    limits.check_text(what, value, SHORT_TEXT)
    return value or None


def _link(value: Any, what: str) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a link")
    try:
        return check_url(value)
    except ValueError as exc:
        raise ValueError(f"{what}: {exc}") from None


_LABELS = {"demo_url": "the demo link", "deck_url": "the deck link", "submission_url": "the submission link",
           "placement": "the placement", "prize_won": "the prize won", "payout_status": "the payout status",
           "results_at": "the results date"}


def _checked(name: str, value: Any) -> str | None:
    """One ``update`` field as stored, or ValueError saying what's wrong."""
    what = _LABELS.get(name)
    if what is None:
        raise ValueError(f"{name!r} isn't a link or an outcome")
    if name in LINK_FIELDS:
        return _link(value, what)
    if name == "payout_status":
        if value is not None and value not in PAYOUT_STATES:
            raise ValueError(f"{what} must be pending, paid or empty")
        return value
    if name == "results_at":
        if value is not None and not isinstance(value, datetime):
            raise ValueError(f"{what} must be a time")
        return _iso_opt(_aware_utc(value, what))
    return _one_line(value, what)


class Tracker:
    """One scope's tracked hackathons. All mutating methods raise
    ``KeyError(uid)`` when ``uid`` isn't tracked (except ``track``) and return
    the updated ``Tracked``. Writes are committed immediately."""

    def __init__(self, db: sqlite3.Connection, scope: Scope, *, actor_id: str | None = None,
                 migrate: bool = True) -> None:
        """``scope``: whose board (authorize first: ``scopes.scope_for``).
        ``actor_id``: who is acting, recorded as a note's author; it defaults to
        the user of a personal scope, and a workspace scope needs it for writes
        that record one. Tables come from ``logr.migrations`` (applied here if
        the database is behind). ``migrate=False`` when the caller's ``Store``
        has just migrated this connection: the API does, to keep within its
        statement budget."""
        if not isinstance(scope, Scope):
            raise TypeError(f"Tracker needs a Scope, not {type(scope).__name__} (Scope.user(user_id))")
        self.scope = scope
        self.scope_id = scope.key
        self.actor_id = actor_id if actor_id is not None or scope.is_workspace else scope.user_id
        self.db = db
        if migrate:
            migrations.migrate(db)

    def _actor(self) -> str:
        if self.actor_id is None:
            raise ValueError(f"no actor: a Tracker on {self.scope_id} needs actor_id to record who did this")
        return self.actor_id

    # --- internals ---------------------------------------------------------

    def _exists(self, uid: str) -> bool:
        """Tracked and not in the trash."""
        return self.db.execute(f"SELECT 1 FROM tracked WHERE scope_id=? AND uid=? AND {_LIVE}",
                               (self.scope_id, uid)).fetchone() is not None

    def _require(self, uid: str) -> None:
        if not self._exists(uid):
            raise KeyError(uid)

    def _touch(self, uid: str) -> None:
        """Bump ``updated_at``. Call inside the mutation's transaction."""
        self.db.execute("UPDATE tracked SET updated_at=? WHERE scope_id=? AND uid=?",
                        (_iso(utcnow()), self.scope_id, uid))

    def _get_or_raise(self, uid: str) -> Tracked:
        t = self.get(uid)
        if t is None:  # pragma: no cover - only if deleted concurrently
            raise KeyError(uid)
        return t

    def _require_item(self, uid: str, item_id: int) -> None:
        self._require(uid)
        row = self.db.execute("SELECT 1 FROM tracked_checklist WHERE scope_id=? AND uid=? AND id=?",
                              (self.scope_id, uid, item_id)).fetchone()
        if row is None:
            raise KeyError(item_id)

    def _active_count(self) -> int:
        return self.db.execute(f"SELECT COUNT(*) FROM tracked WHERE scope_id=? AND {_LIVE}",
                               (self.scope_id,)).fetchone()[0]

    def track(self, uid: str, status: Status = Status.INTERESTED) -> Tracked:
        """Start tracking. Idempotent: if already tracked, returns it unchanged
        (the ``status`` argument is ignored then). One in the trash is restored
        as it was (``restore``). Records an initial history entry (old=None)."""
        status = Status(status)
        if self.in_trash(uid):
            return self.restore(uid)
        if not self._exists(uid):
            limits.check_count(self._active_count(), limits.TRACKED_MAX, "tracked hackathons (untrack some first)")
            now = _iso(utcnow())
            with self.db:
                # ON CONFLICT: another request may have tracked it since the check
                cur = self.db.execute(
                    "INSERT INTO tracked (scope_id, uid, status, added_at, updated_at)"
                    " VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
                    (self.scope_id, uid, status.value, now, now))
                if cur.rowcount == 1:
                    self.db.execute(
                        "INSERT INTO tracked_status_history (scope_id, uid, old_status, new_status, changed_at, note)"
                        " VALUES (?,?,NULL,?,?,NULL)",
                        (self.scope_id, uid, status.value, now))
                    self._log(uid, "tracked")
                    manual.adopt(self.db, uid, self.scope)  # one added by hand is the workspace's from now on
        return self._get_or_raise(uid)

    def untrack(self, uid: str) -> bool:
        """Move it to the trash, with everything attached, for ``TRASH_DAYS``
        (``restore`` brings it back). False if it wasn't tracked. The trash
        holds at most ``limits.TRACKED_MAX`` hackathons: the oldest one in it
        is deleted for good to make room."""
        if not self._exists(uid):
            return False
        with self.db:
            full = self.db.execute(
                f"SELECT uid FROM tracked WHERE scope_id=? AND deleted_at IS NOT NULL {_NEWEST_TRASH}"
                " LIMIT -1 OFFSET ?", (self.scope_id, max(limits.TRACKED_MAX - 1, 0))).fetchall()
            for (old,) in full:
                delete_rows(self.db, self.scope_id, old)
            cur = self.db.execute(f"UPDATE tracked SET deleted_at=? WHERE scope_id=? AND uid=? AND {_LIVE}",
                                  (_iso(utcnow()), self.scope_id, uid))
            if cur.rowcount:
                self._log(uid, "untracked")
        return cur.rowcount > 0

    def in_trash(self, uid: str) -> bool:
        return self.db.execute("SELECT 1 FROM tracked WHERE scope_id=? AND uid=? AND deleted_at IS NOT NULL",
                               (self.scope_id, uid)).fetchone() is not None

    def trash(self) -> list[Tracked]:
        """What's in the trash, most recently untracked first."""
        rows = self.db.execute(f"{_ROW} WHERE scope_id=? AND deleted_at IS NOT NULL {_NEWEST_TRASH}",
                               (self.scope_id,)).fetchall()
        return self._build_many(rows)

    def restore(self, uid: str) -> Tracked:
        """Take it out of the trash, as it was. KeyError if it isn't there;
        ``LimitReached`` if that would go over ``limits.TRACKED_MAX``."""
        if not self.in_trash(uid):
            raise KeyError(uid)
        limits.check_count(self._active_count(), limits.TRACKED_MAX, "tracked hackathons (untrack some first)")
        with self.db:
            self.db.execute("UPDATE tracked SET deleted_at=NULL WHERE scope_id=? AND uid=?", (self.scope_id, uid))
            self._touch(uid)
            self._log(uid, "restored")
        return self._get_or_raise(uid)

    def purge(self, uid: str) -> bool:
        """Delete it now, in the trash or not, with everything attached. False
        if there was nothing to delete. On a workspace's board only its owner
        may (``Forbidden``): it skips the trash and takes every member's notes
        with it, so an editor moves it to the trash instead (Phase 9 review)."""
        if self.scope.is_workspace:
            role = scopes.role_of(self.db, self._actor(), self.scope.workspace_id)
            if role is None:
                raise scopes.NotFound(f"no workspace {self.scope.workspace_id}")
            if role is not Role.OWNER:
                raise Forbidden(f"deleting for good needs the owner role in the workspace; you are "
                                f"{'an' if role is Role.EDITOR else 'a'} {role.value}: move it to the trash instead")
        with self.db:
            n = delete_rows(self.db, self.scope_id, uid)
            if n:
                self._log(uid, "deleted")
        return n > 0

    def get(self, uid: str) -> Tracked | None:
        """The tracked hackathon (archived or not); None if it isn't tracked or is in the trash."""
        row = self.db.execute(f"{_ROW} WHERE scope_id=? AND uid=? AND {_LIVE}", (self.scope_id, uid)).fetchone()
        return self._build(row) if row is not None else None

    def _build(self, row: sqlite3.Row | tuple) -> Tracked:
        return self._build_many([row])[0]

    def _build_many(self, rows: Sequence[sqlite3.Row | tuple]) -> list[Tracked]:
        """Tracked records for ``tracked`` rows, with team and checklist loaded in
        one query each (not two per row)."""
        if not rows:
            return []
        uids = [tuple(r)[0] for r in rows]
        where, args = self._uids_clause(uids)
        team: dict[str, list[str]] = {u: [] for u in uids}
        for uid, name in self.db.execute(f"SELECT uid, name FROM tracked_team WHERE {where} ORDER BY id", args):
            if uid in team:  # the user-wide query also returns rows filtered out
                team[uid].append(name)
        checklist: dict[str, list[ChecklistItem]] = {u: [] for u in uids}
        for uid, i, text, done, due, assignee in self.db.execute(
                f"SELECT uid, id, text, done, due_at, assignee_id FROM tracked_checklist WHERE {where} ORDER BY id",
                args):
            if uid in checklist:
                checklist[uid].append(ChecklistItem(id=int(i), text=text, done=bool(done), due_at=_dt_opt(due),
                                                    assignee_id=assignee))
        out = []
        for row in rows:
            uid, status, added_at, updated_at, repo_url, notes, *depth = tuple(row)
            extra: dict[str, Any] = {k: (_dt_opt(v) if k in _TIMES else v) for k, v in zip(_DEPTH, depth, strict=True)}
            out.append(Tracked(uid=uid, status=Status(status), added_at=_dt(added_at), updated_at=_dt(updated_at),
                               repo_url=repo_url, team=team[uid], checklist=checklist[uid],
                               note_entries=_notes_of(notes), **extra))
        return out

    def _uids_clause(self, uids: list[str]) -> tuple[str, list[str]]:
        """``scope_id=? AND uid IN (...)`` for a few uids; just ``scope_id=?`` (and
        filter in Python) for many, which stays under SQLite's variable limit."""
        if len(uids) <= 50:
            return f"scope_id=? AND uid IN ({','.join('?' * len(uids))})", [self.scope_id, *uids]
        return "scope_id=?", [self.scope_id]

    def all(self, statuses: Iterable[Status] | None = None, *, include_archived: bool = False) -> list[Tracked]:
        """Every tracked hackathon (optionally only these statuses), oldest added
        first. Never the ones in the trash; archived ones only with
        ``include_archived``: what reminders and the calendar feed go over is
        what's active."""
        sql = f"{_ROW} WHERE scope_id=? AND {_LIVE}"
        if not include_archived:
            sql += " AND archived_at IS NULL"
        args: list[str] = [self.scope_id]
        if statuses is not None:
            wanted = sorted({Status(s).value for s in statuses})
            if not wanted:
                return []
            sql += f" AND status IN ({','.join('?' * len(wanted))})"
            args += wanted
        sql += " ORDER BY added_at, rowid"
        return self._build_many(self.db.execute(sql, args).fetchall())

    def set_status(self, uid: str, status: Status, note: str | None = None) -> Tracked:
        """Change status and record it. Setting the current status again is a no-op
        (no history entry)."""
        status = Status(status)
        limits.check_text("the status note", note or "", limits.STATUS_NOTE_CHARS)
        cur = self.get(uid)
        if cur is None:
            raise KeyError(uid)
        if cur.status is status:
            return cur
        now = _iso(utcnow())
        with self.db:
            self.db.execute("UPDATE tracked SET status=?, updated_at=? WHERE scope_id=? AND uid=?",
                            (status.value, now, self.scope_id, uid))
            self.db.execute(
                "INSERT INTO tracked_status_history (scope_id, uid, old_status, new_status, changed_at, note)"
                " VALUES (?,?,?,?,?,?)",
                (self.scope_id, uid, cur.status.value, status.value, now, note))
            # keep the latest limits.HISTORY_MAX: flipping a status back and forth can't fill the disk
            self.db.execute(
                "DELETE FROM tracked_status_history WHERE scope_id=? AND uid=? AND id NOT IN"
                " (SELECT id FROM tracked_status_history WHERE scope_id=? AND uid=? ORDER BY id DESC LIMIT ?)",
                (self.scope_id, uid, self.scope_id, uid, limits.HISTORY_MAX))
            self._log(uid, "status", f"{cur.status.value}>{status.value}")
        return self._get_or_raise(uid)

    def history(self, uid: str) -> list[StatusChange]:
        """Oldest first. Empty list if not tracked."""
        return self.histories([uid])[uid]

    def histories(self, uids: list[str]) -> dict[str, list[StatusChange]]:
        """``history`` for several hackathons in one query."""
        out: dict[str, list[StatusChange]] = {u: [] for u in uids}
        if not uids:
            return out
        where, args = self._uids_clause(uids)
        for uid, o, n, at, note in self.db.execute(
                f"SELECT uid, old_status, new_status, changed_at, note FROM tracked_status_history"
                f" WHERE {where} ORDER BY id", args):
            if uid in out:
                out[uid].append(StatusChange(old=Status(o) if o is not None else None, new=Status(n),
                                             changed_at=_dt(at), note=note))
        return out

    def append_note(self, uid: str, text: str, now: datetime | None = None) -> Tracked:
        """Add a note by the actor, dated ``now``. ``Tracked.notes`` shows it as a
        line ``"[YYYY-MM-DD HH:MM UTC] text"`` after the others."""
        cur = self.get(uid)
        if cur is None:
            raise KeyError(uid)
        author = self._actor()
        text = text.strip()
        limits.check_text("a note", text, limits.NOTE_CHARS)
        when = _aware_utc(now, "now") or utcnow()
        new = Note(id=0, text=text, created_at=when, author_id=author)
        if len(render_notes([*cur.note_entries, new])) > limits.NOTES_TOTAL:
            raise limits.LimitReached(f"this hackathon's notes are full ({limits.NOTES_TOTAL} characters)")
        with self.db:
            self.db.execute("INSERT INTO tracked_notes (scope_id, uid, author_id, text, created_at) VALUES (?,?,?,?,?)",
                            (self.scope_id, uid, author, text, _iso(when)))
            self._touch(uid)
            self._log(uid, "note")
        return self._get_or_raise(uid)

    # --- notes: edit and delete (Phase 9.4) --------------------------------------

    def _note_for_change(self, uid: str, note_id: int, others: bool) -> tuple[Tracked, Note]:
        """The note, if the actor may change it. On a personal board every note
        is the owner's; in a workspace only its author may, or an owner who says
        so (``others``: the API passes it for the owner role). KeyError if the
        note isn't on this hackathon of this board; ``Forbidden`` otherwise."""
        cur = self.get(uid)
        if cur is None:
            raise KeyError(uid)
        note = next((n for n in cur.note_entries if n.id == note_id), None)
        if note is None:
            raise KeyError(note_id)
        if self.scope.is_workspace and not others and note.author_id != self._actor():
            raise Forbidden("only the note's author or a workspace owner can change it")
        return cur, note

    def edit_note(self, uid: str, note_id: int, text: str, *, others: bool = False) -> Tracked:
        """Change a note's text (its date stays; ``edited_at`` is set)."""
        cur, note = self._note_for_change(uid, note_id, others)
        text = (text or "").strip()
        if not text:
            raise ValueError("note text is empty")
        limits.check_text("a note", text, limits.NOTE_CHARS)
        after = [Note(n.id, text if n.id == note_id else n.text, n.created_at, n.author_id)
                 for n in cur.note_entries]
        if len(render_notes(after)) > limits.NOTES_TOTAL:
            raise limits.LimitReached(f"this hackathon's notes are full ({limits.NOTES_TOTAL} characters)")
        with self.db:
            self.db.execute("UPDATE tracked_notes SET text=?, edited_at=? WHERE scope_id=? AND uid=? AND id=?",
                            (text, _iso(utcnow()), self.scope_id, uid, note.id))
            self._touch(uid)
        return self._get_or_raise(uid)

    def delete_note(self, uid: str, note_id: int, *, others: bool = False) -> Tracked:
        _, note = self._note_for_change(uid, note_id, others)
        with self.db:
            self.db.execute("DELETE FROM tracked_notes WHERE scope_id=? AND uid=? AND id=?",
                            (self.scope_id, uid, note.id))
            self._touch(uid)
        return self._get_or_raise(uid)

    def set_repo(self, uid: str, url: str | None) -> Tracked:
        self._require(uid)
        url = (url or "").strip() or None
        limits.check_text("the repo URL", url or "", limits.URL_CHARS)
        with self.db:
            self.db.execute("UPDATE tracked SET repo_url=? WHERE scope_id=? AND uid=?", (url, self.scope_id, uid))
            self._touch(uid)
        return self._get_or_raise(uid)

    # --- submission links and the outcome (Phase 9.4) -----------------------------

    def update(self, uid: str, changes: Mapping[str, Any]) -> Tracked:
        """Set any of ``LINK_FIELDS`` and ``OUTCOME_FIELDS`` (None or empty
        clears one), checked as people type them: https links like every link
        a person adds (``manual.check_url``), one-line text up to
        ``SHORT_TEXT`` characters, a payout status of ``PAYOUT_STATES``, a
        timezone-aware results date. All or nothing: ValueError names the
        first field that's wrong, and nothing is written."""
        values = {name: _checked(name, value) for name, value in changes.items()}
        self._require(uid)
        if not values:
            return self._get_or_raise(uid)
        sets = ", ".join(f"{name}=?" for name in values)  # names come from _LABELS only
        with self.db:
            self.db.execute(f"UPDATE tracked SET {sets} WHERE scope_id=? AND uid=?",
                            (*values.values(), self.scope_id, uid))
            self._touch(uid)
        return self._get_or_raise(uid)

    # --- archive (Phase 9.4) ----------------------------------------------------

    def archive(self, uid: str) -> Tracked:
        """Put it away: still tracked (it opens and can be changed), but out of
        the active list, deadline reminders and the calendar feed. Archiving
        again keeps the first date."""
        self._require(uid)
        with self.db:
            cur = self.db.execute("UPDATE tracked SET archived_at=? WHERE scope_id=? AND uid=? AND archived_at IS NULL",
                                  (_iso(utcnow()), self.scope_id, uid))
            self._touch(uid)
            if cur.rowcount:  # archiving again isn't news
                self._log(uid, "archived")
        return self._get_or_raise(uid)

    def unarchive(self, uid: str) -> Tracked:
        self._require(uid)
        with self.db:
            cur = self.db.execute("UPDATE tracked SET archived_at=NULL WHERE scope_id=? AND uid=?"
                                  " AND archived_at IS NOT NULL", (self.scope_id, uid))
            self._touch(uid)
            if cur.rowcount:
                self._log(uid, "unarchived")
        return self._get_or_raise(uid)

    def archive_finished(self, listing_of: Callable[[str], Hackathon | None], now: datetime) -> list[str]:
        """Archive every active hackathon that's ``finished``; ``listing_of``
        gives the record to judge by (the merged group's best). Returns their
        uids, oldest added first."""
        done = [t.uid for t in self.all() if finished(listing_of(t.uid), t, now)]
        if done:
            stamp = _iso(utcnow())
            with self.db:
                self.db.executemany(
                    "UPDATE tracked SET archived_at=?, updated_at=? WHERE scope_id=? AND uid=? AND archived_at IS NULL",
                    [(stamp, stamp, self.scope_id, uid) for uid in done])
                for uid in done:
                    self._log(uid, "archived")
        return done

    def add_member(self, uid: str, name: str) -> Tracked:
        """Add a teammate; a case-insensitive duplicate is ignored. Name is stripped;
        empty raises ValueError."""
        name = (name or "").strip()
        if not name:
            raise ValueError("team member name is empty")
        limits.check_text("a teammate's name", name, limits.NAME_CHARS)
        self._require(uid)
        known = {r[0] for r in self.db.execute("SELECT name_key FROM tracked_team WHERE scope_id=? AND uid=?",
                                               (self.scope_id, uid))}
        if name.casefold() not in known:
            limits.check_count(len(known), limits.TEAM_MAX, "teammates per hackathon")
        with self.db:
            cur = self.db.execute("INSERT INTO tracked_team (scope_id, uid, name, name_key) VALUES (?,?,?,?)"
                                  " ON CONFLICT DO NOTHING", (self.scope_id, uid, name, name.casefold()))
            if cur.rowcount == 1:
                self._touch(uid)
        return self._get_or_raise(uid)

    def remove_member(self, uid: str, name: str) -> Tracked:
        """Case-insensitive. Raises ValueError if not on the team."""
        self._require(uid)
        key = (name or "").strip().casefold()
        with self.db:
            cur = self.db.execute("DELETE FROM tracked_team WHERE scope_id=? AND uid=? AND name_key=?",
                                  (self.scope_id, uid, key))
            if cur.rowcount == 0:
                raise ValueError(f"{name!r} is not on the team")
            self._touch(uid)
        return self._get_or_raise(uid)

    def add_todo(self, uid: str, text: str, due_at: datetime | None = None,
                 assignee_id: str | None = None) -> ChecklistItem:
        """Empty text raises ValueError; naive due_at raises ValueError.
        ``assignee_id`` (Phase 9.2): a member of the workspace (ValueError otherwise)."""
        text = (text or "").strip()
        if not text:
            raise ValueError("todo text is empty")
        limits.check_text("a to-do", text, limits.TODO_CHARS)
        due = _aware_utc(due_at, "due_at")
        assignee_id = self._assignee(assignee_id)
        self._require(uid)
        n = self.db.execute("SELECT COUNT(*) FROM tracked_checklist WHERE scope_id=? AND uid=?",
                            (self.scope_id, uid)).fetchone()[0]
        limits.check_count(n, limits.TODOS_MAX, "to-dos per hackathon")
        with self.db:
            cur = self.db.execute(
                "INSERT INTO tracked_checklist (scope_id, uid, text, done, due_at, assignee_id) VALUES (?,?,?,0,?,?)",
                (self.scope_id, uid, text, _iso_opt(due), assignee_id))
            self._touch(uid)
        assert cur.lastrowid is not None
        return ChecklistItem(id=cur.lastrowid, text=text, done=False, due_at=due, assignee_id=assignee_id)

    _KEEP: Any = object()  # edit_todo: "leave this as it is"

    def edit_todo(self, uid: str, item_id: int, *, text: Any = _KEEP, due_at: Any = _KEEP) -> Tracked:
        """Change a to-do's text and/or due date (``due_at=None`` clears it),
        checked as ``add_todo`` checks them. KeyError if the item doesn't
        belong to ``uid``."""
        sets: dict[str, str | None] = {}
        if text is not self._KEEP:
            text = (text or "").strip()
            if not text:
                raise ValueError("todo text is empty")
            limits.check_text("a to-do", text, limits.TODO_CHARS)
            sets["text"] = text
        if due_at is not self._KEEP:
            sets["due_at"] = _iso_opt(_aware_utc(due_at, "due_at"))
        self._require_item(uid, item_id)
        if sets:
            with self.db:
                self.db.execute(f"UPDATE tracked_checklist SET {', '.join(f'{k}=?' for k in sets)}"
                                " WHERE scope_id=? AND uid=? AND id=?", (*sets.values(), self.scope_id, uid, item_id))
                self._touch(uid)
        return self._get_or_raise(uid)

    def set_todo_done(self, uid: str, item_id: int, done: bool = True) -> Tracked:
        """Raises KeyError if the item doesn't belong to ``uid``."""
        self._require_item(uid, item_id)
        with self.db:
            cur = self.db.execute("UPDATE tracked_checklist SET done=? WHERE scope_id=? AND uid=? AND id=? AND done!=?",
                                  (int(bool(done)), self.scope_id, uid, item_id, int(bool(done))))
            self._touch(uid)
            if cur.rowcount and done:
                self._log(uid, "todo_done", self._todo_text(item_id))
        return self._get_or_raise(uid)

    def remove_todo(self, uid: str, item_id: int) -> Tracked:
        """Raises KeyError if the item doesn't belong to ``uid``."""
        self._require_item(uid, item_id)
        with self.db:
            self.db.execute("DELETE FROM tracked_checklist WHERE scope_id=? AND uid=? AND id=?",
                            (self.scope_id, uid, item_id))
            self._touch(uid)
        return self._get_or_raise(uid)

    # --- Phase 9.2: to-do assignees and the workspace activity log ----------

    def set_todo_assignee(self, uid: str, item_id: int, assignee_id: str | None) -> Tracked:
        """Assign a to-do to a member of the workspace (None: to everyone).
        Raises KeyError if the item doesn't belong to ``uid``."""
        self._require_item(uid, item_id)  # first: someone else's to-do is "no such to-do", whoever is named
        assignee_id = self._assignee(assignee_id)
        with self.db:
            self.db.execute("UPDATE tracked_checklist SET assignee_id=? WHERE scope_id=? AND uid=? AND id=?",
                            (assignee_id, self.scope_id, uid, item_id))
            self._touch(uid)
        return self._get_or_raise(uid)

    def _assignee(self, assignee_id: str | None) -> str | None:
        """Who a to-do is for: a current member of this workspace. On your own
        board there is nobody else, so only yourself (stored as None)."""
        if assignee_id is None:
            return None
        if not self.scope.is_workspace:
            if assignee_id != self.scope.user_id:
                raise ValueError("only a to-do on a workspace's board can be assigned to someone else")
            return None
        if scopes.role_of(self.db, assignee_id, self.scope.workspace_id) is None:
            raise ValueError("a to-do can only be assigned to a member of the workspace")
        return assignee_id

    def _todo_text(self, item_id: int) -> str | None:
        row = self.db.execute("SELECT text FROM tracked_checklist WHERE scope_id=? AND id=?",
                              (self.scope_id, item_id)).fetchone() if self.scope.is_workspace else None
        return row[0] if row else None

    def _log(self, uid: str, kind: str, detail: str | None = None) -> None:
        """Record a change on a workspace's board in its activity log
        (``workspace_events``), inside the change's transaction. A personal
        board has no log; a workspace Tracker without an actor (a reader) logs
        nothing. Phase 9.4's housekeeping is logged too: untracked (into the
        trash), restored, deleted (for good), archived, unarchived."""
        if not self.scope.is_workspace or self.actor_id is None:
            return
        self.db.execute("INSERT INTO workspace_events (workspace_id, uid, actor_id, kind, detail, at)"
                        " VALUES (?,?,?,?,?,?)",
                        (self.scope.workspace_id, uid, self.actor_id, kind, detail, _iso(utcnow())))


def upcoming(h: Hackathon | None, t: Tracked, now: datetime) -> list[Deadline]:
    """What *you* still have to act on, soonest first, all ``>= now``:

    - terminal status (won/lost/rejected/withdrawn): nothing, not even todos.
    - interested: all of ``h.deadlines()``.
    - applied / waitlisted / accepted / registered / team_formed:
      ``h.deadlines()`` minus "registration closes" (you're already in, or
      have applied).
    - submitted / shortlisted: only submission rounds that haven't *started* yet
      (later stages, e.g. a prototype round after the idea round). The deadline
      you just submitted for, or the generic "submission due", no longer applies.
    - accepted / registered / team_formed / shortlisted (``ATTENDING``) also get
      ``h.milestones()``: when the event (or a finale or demo day) starts, since
      you're going. Without it a registered Luma event, whose only deadline is
      its start, had nothing left. Applied and waitlisted don't: you may not go.
    - plus every not-done checklist item with a due date, labelled ``"todo: <text>"``
      (approximate=False).

    ``h`` may be None (listing vanished from the store); then only todos count.
    """
    if t.status in TERMINAL:
        return []
    out: list[Deadline] = []
    if h is not None:
        if t.status in (Status.SUBMITTED, Status.SHORTLISTED):
            ds = [Deadline(f"{r.name} ends", r.ends_at, r.approximate) for r in h.rounds
                  if r.kind is RoundKind.SUBMISSION and r.ends_at and r.starts_at and r.starts_at > now]
        else:
            ds = h.deadlines()
            if t.status is not Status.INTERESTED:
                ds = [d for d in ds if d.label != "registration closes"]
        if t.status in ATTENDING:
            ds = ds + h.milestones()
        out.extend(ds)
    out.extend(Deadline(f"todo: {item.text}", item.due_at, False)
               for item in t.checklist if not item.done and item.due_at is not None)
    out = [d for d in out if d.at >= now]
    out.sort(key=lambda d: d.at)  # stable: listing deadlines before todos on a tie
    return out


def next_action(h: Hackathon | None, t: Tracked, now: datetime) -> Deadline | None:
    """First item of ``upcoming`` or None."""
    items = upcoming(h, t, now)
    return items[0] if items else None


def ended_at(h: Hackathon | None) -> datetime | None:
    """When the hackathon is over: the latest of its end, start, submission
    deadline and round dates (None if it gives none of them). Registration
    closing says nothing about when the event ends, so it doesn't count."""
    if h is None:
        return None
    dates = [d for d in (h.ends_at, h.starts_at, h.submission_deadline) if d is not None]
    dates += [d for r in h.rounds for d in (r.starts_at, r.ends_at) if d is not None]
    return max(dates) if dates else None


def finished(h: Hackathon | None, t: Tracked, now: datetime) -> bool:
    """Done with: an outcome status (``TERMINAL``), or the hackathon is over
    (``ended_at`` is past). A listing that's gone, or gives no dates, isn't
    over: nobody can say."""
    if t.status in TERMINAL:
        return True
    end = ended_at(h)
    return end is not None and end < now
