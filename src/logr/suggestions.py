"""Suggestions for the public catalog (Phase 8.4, "Suggest for everyone").

A signed-in user proposes a hackathon: a new one, or a copy of one they added
by hand (which stays private and theirs). It waits in the ``suggestions`` table
until an admin approves, edits or rejects it. Approval adds a public listing,
``source=community`` with ``source_id`` the suggestion's id, through
``Store.upsert_many`` in the same transaction as the decision, so the catalog
version moves and every web process shows it.

Credit: the listing shows "Suggested by @<login>" only if the suggester asked
for it (off unless they do), and only a public user name: a GitHub login. A
Google account's login is its email address, so a Google (or local) user can't
ask for credit (``NoPublicName``), and nothing from a Google account is ever
published. The suggester can withdraw the credit at any time, also after
approval (``withdraw_credit``), which takes their name off the listing.

Limits: ``SUGGESTIONS_PENDING_MAX`` waiting per user, ``SUGGESTIONS_DAY_MAX``
made in any 24 hours. The admin is warned when a public listing already has the
same link or looks like the same event (``duplicates``); listings people added
by hand are private, so they are never compared.

The row's ``data`` is the proposed ``ListingFields`` as JSON plus ``credit``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from logr import manual
from logr.dedupe import dates_match, normalize, titles_match
from logr.limits import SUGGESTIONS_DAY_MAX, SUGGESTIONS_PENDING_MAX, LimitReached, check_count
from logr.manual import ListingFields
from logr.models import Hackathon, Source, utcnow
from logr.store import Store

PENDING, APPROVED, REJECTED = "pending", "approved", "rejected"
STATUSES = (PENDING, APPROVED, REJECTED)
REASON_CHARS = 500
TAKEN_DOWN = "Taken down"
DELETED = "(deleted)"  # reviewed_by of an admin whose account was deleted


class NotFound(LookupError):
    pass


class NotPending(ValueError):
    """Already approved or rejected: decided once, by one admin."""


class NoPublicName(ValueError):
    """Credit asked for by an account with no public user name to show."""


NO_PUBLIC_NAME = ("credit shows a GitHub user name, and this account has none (a Google account's login is its "
                  "email address, which Logr never shows): send it without credit")


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


@dataclass(frozen=True)
class Suggestion:
    id: int
    user_id: str
    listing: ListingFields
    credit: bool  # show the suggester's GitHub login on the listing once approved
    status: str
    created_at: datetime
    reviewed_by: str | None
    reviewed_at: datetime | None
    reason: str | None
    uid: str | None  # the community listing an approval made

    @classmethod
    def from_row(cls, r: sqlite3.Row | Sequence[Any]) -> Suggestion:
        sid, user_id, data, status, created_at, reviewed_by, reviewed_at, reason, uid = tuple(r)
        d = json.loads(data)
        credit = bool(d.pop("credit", False))
        return cls(id=sid, user_id=user_id, listing=ListingFields.model_validate(d), credit=credit, status=status,
                   created_at=_dt(created_at) or utcnow(), reviewed_by=reviewed_by, reviewed_at=_dt(reviewed_at),
                   reason=reason, uid=uid)


_COLS = "id, user_id, data, status, created_at, reviewed_by, reviewed_at, reason, uid"


def _data(listing: ListingFields, credit: bool) -> str:
    return json.dumps(listing.model_dump(mode="json") | {"credit": credit}, sort_keys=True)


def get(db: sqlite3.Connection, sid: int) -> Suggestion | None:
    r = db.execute(f"SELECT {_COLS} FROM suggestions WHERE id = ?", (sid,)).fetchone()
    return Suggestion.from_row(r) if r else None


def _require(db: sqlite3.Connection, sid: int) -> Suggestion:
    s = get(db, sid)
    if s is None:
        raise NotFound(f"no suggestion #{sid}")
    return s


def public_name(db: sqlite3.Connection, user_id: str) -> str | None:
    """The name "Suggested by" may show for this user: their GitHub login.
    None for any other account (a Google login is an email address)."""
    row = db.execute("SELECT provider, login FROM users WHERE id = ?", (user_id,)).fetchone()
    return row[1] if row is not None and row[0] == "github" and row[1] else None


def check_can_suggest(db: sqlite3.Connection, user_id: str, *, credit: bool, now: datetime) -> None:
    """What ``suggest`` checks before it queues one: ``NoPublicName`` for credit
    without a public user name, ``LimitReached`` past the user's limits.
    Phase 10.1 asks first, so a confirmed draft isn't saved when its
    suggestion would be refused."""
    if credit and public_name(db, user_id) is None:
        raise NoPublicName(NO_PUBLIC_NAME)
    pending = db.execute("SELECT COUNT(*) FROM suggestions WHERE user_id = ? AND status = ?",
                         (user_id, PENDING)).fetchone()[0]
    check_count(pending, SUGGESTIONS_PENDING_MAX, "suggestions waiting for review")
    today = db.execute("SELECT COUNT(*) FROM suggestions WHERE user_id = ? AND created_at > ?",
                       (user_id, _iso(now - timedelta(days=1)))).fetchone()[0]
    check_count(today, SUGGESTIONS_DAY_MAX, "suggestions a day")


def suggest(db: sqlite3.Connection, user_id: str, listing: ListingFields, *, credit: bool = False,
            now: datetime | None = None) -> Suggestion:
    """Queue a suggestion for review, within the user's limits. ``credit``
    needs a public user name (``NoPublicName``)."""
    now = now or utcnow()
    check_can_suggest(db, user_id, credit=credit, now=now)
    with db:
        cur = db.execute("INSERT INTO suggestions (user_id, data, status, created_at) VALUES (?, ?, ?, ?)",
                         (user_id, _data(listing, credit), PENDING, _iso(now)))
    assert cur.lastrowid is not None
    return _require(db, cur.lastrowid)


def suggest_own(store: Store, user_id: str, uid: str, *, credit: bool = False,
                now: datetime | None = None) -> Suggestion:
    """Suggest a copy of a listing the user added by hand (``manual.NotYours``
    for anyone else's). Theirs stays private; approval makes a separate one."""
    h = manual.get(store, user_id, uid)
    return suggest(store.db, user_id, ListingFields.from_hackathon(h), credit=credit, now=now)


def mine(db: sqlite3.Connection, user_id: str) -> list[Suggestion]:
    return [Suggestion.from_row(r) for r in db.execute(
        f"SELECT {_COLS} FROM suggestions WHERE user_id = ? ORDER BY id DESC", (user_id,))]


def review_queue(db: sqlite3.Connection, status: str | None = PENDING) -> list[Suggestion]:
    """Suggestions with this status (None: all); pending ones oldest first."""
    if status is None:
        rows = db.execute(f"SELECT {_COLS} FROM suggestions ORDER BY id DESC")
    else:
        order = "id" if status == PENDING else "reviewed_at DESC, id DESC"
        rows = db.execute(f"SELECT {_COLS} FROM suggestions WHERE status = ? ORDER BY {order}", (status,))
    return [Suggestion.from_row(r) for r in rows]


def logins(db: sqlite3.Connection, user_ids: Iterable[str]) -> dict[str, str]:
    ids = sorted(set(user_ids))
    if not ids:
        return {}
    return dict(db.execute(f"SELECT id, login FROM users WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall())


def edit(db: sqlite3.Connection, sid: int, listing: ListingFields) -> Suggestion:
    """An admin corrects a pending suggestion before deciding."""
    with db:
        cur = db.execute("UPDATE suggestions SET data = ? WHERE id = ? AND status = ?",
                         (_data(listing, _require(db, sid).credit), sid, PENDING))
    if cur.rowcount != 1:
        raise NotPending(f"suggestion #{sid} was already reviewed")
    return _require(db, sid)


def approve(store: Store, sid: int, admin_id: str, *, now: datetime | None = None) -> Suggestion:
    """Add it to the public catalog as a community listing. The decision and
    the listing are one transaction: if storing the listing fails, the
    suggestion is still pending."""
    s = _require(store.db, sid)
    if s.status != PENDING:
        raise NotPending(f"suggestion #{sid} was already reviewed")
    credit = public_name(store.db, s.user_id) if s.credit else None
    h = s.listing.to_hackathon(Source.COMMUNITY, str(sid), suggested_by=credit)
    with store.db:
        cur = store.db.execute(
            "UPDATE suggestions SET status = ?, reviewed_by = ?, reviewed_at = ?, reason = NULL, uid = ?"
            " WHERE id = ? AND status = ?", (APPROVED, admin_id, _iso(now or utcnow()), h.uid, sid, PENDING))
        if cur.rowcount != 1:
            raise NotPending(f"suggestion #{sid} was already reviewed")
        store.upsert_many([h])  # commits both; bumps the catalog version
    return _require(store.db, sid)


def withdraw_credit(db: sqlite3.Connection, user_id: str, sid: int) -> Suggestion:
    """The suggester takes their name off: the suggestion no longer asks for
    credit and, once approved, its public listing no longer shows who
    suggested it (the catalog version moves). ``NotFound`` for a suggestion
    that isn't theirs."""
    s = get(db, sid)
    if s is None or s.user_id != user_id:
        raise NotFound(f"no suggestion #{sid} of yours")
    with db:
        db.execute("UPDATE suggestions SET data = ? WHERE id = ?", (_data(s.listing, False), sid))
        if s.uid is not None:
            _uncredit(db, s.uid)
    return _require(db, sid)


def _uncredit(db: sqlite3.Connection, uid: str) -> bool:
    """Take the credit off one community listing, in the caller's transaction;
    True if it had one. The catalog_version trigger sees the change."""
    row = db.execute("SELECT data FROM hackathons WHERE uid = ? AND source = ?",
                     (uid, Source.COMMUNITY.value)).fetchone()
    if row is None:
        return False
    data = json.loads(row[0])
    if data.get("suggested_by") is None:
        return False
    data["suggested_by"] = None
    db.execute("UPDATE hackathons SET data = ? WHERE uid = ?", (json.dumps(data, sort_keys=True), uid))
    return True


def _reason(text: str) -> str:
    out = " ".join(text.split())
    if not out:
        raise ValueError("give a reason")
    if len(out) > REASON_CHARS:
        raise LimitReached(f"the reason is too long: at most {REASON_CHARS} characters")
    return out


def reject(db: sqlite3.Connection, sid: int, admin_id: str, reason: str, *,
           now: datetime | None = None) -> Suggestion:
    """Turn it down; the suggester sees the reason."""
    why = _reason(reason)
    _require(db, sid)
    with db:
        cur = db.execute("UPDATE suggestions SET status = ?, reviewed_by = ?, reviewed_at = ?, reason = ?"
                         " WHERE id = ? AND status = ?", (REJECTED, admin_id, _iso(now or utcnow()), why, sid, PENDING))
    if cur.rowcount != 1:
        raise NotPending(f"suggestion #{sid} was already reviewed")
    return _require(db, sid)


def take_down(store: Store, uid: str, admin_id: str, reason: str = "", *, now: datetime | None = None) -> None:
    """Remove a community listing from the catalog (only those: synced listings
    come back with the next sync, and listings added by hand are private). Its
    suggestion becomes rejected, with the reason. People who tracked it keep
    their notes and to-dos."""
    h = store.get(uid)
    if h is None or h.source is not Source.COMMUNITY:
        raise NotFound(f"no community listing {uid!r}")
    why = f"{TAKEN_DOWN}: {_reason(reason)}" if reason.strip() else TAKEN_DOWN
    with store.db:
        for table in ("date_changes", "enrichments"):
            store.db.execute(f"DELETE FROM {table} WHERE uid = ?", (uid,))
        store.db.execute("DELETE FROM hackathons WHERE uid = ? AND source = ?", (uid, Source.COMMUNITY.value))
        store.db.execute("UPDATE suggestions SET status = ?, reviewed_by = ?, reviewed_at = ?, reason = ?"
                         " WHERE uid = ?", (REJECTED, admin_id, _iso(now or utcnow()), why, uid))


# --- duplicates --------------------------------------------------------------------


@dataclass(frozen=True)
class Duplicate:
    uid: str
    title: str
    url: str
    source: str
    why: str  # "same link" | "same title and dates"


def link_key(url: str) -> str:
    """A link compared loosely: no scheme, no "www.", case-insensitive host, no
    trailing slash or #fragment. The query is kept: it often names the event."""
    p = urlsplit(url.strip())
    host = (p.hostname or "").lower().removeprefix("www.")
    key = host + p.path.rstrip("/")
    return f"{key}?{p.query}" if p.query else key


class Catalog:
    """The public listings, prepared once for comparing many suggestions."""

    def __init__(self, listings: Iterable[Hackathon]) -> None:
        self.items = [(h, link_key(h.url), normalize(h.title)) for h in listings if h.owner is None]

    def duplicates(self, listing: ListingFields) -> list[Duplicate]:
        cand = listing.to_hackathon(Source.COMMUNITY, "candidate")
        key, toks = link_key(cand.url), normalize(cand.title)
        out = []
        for h, h_key, h_toks in self.items:
            if h_key == key:
                why = "same link"
            elif titles_match(toks, h_toks) and dates_match(cand, h):
                why = "same title and dates"
            else:
                continue
            out.append(Duplicate(uid=h.uid, title=h.title, url=h.url, source=h.source.value, why=why))
        return out


# --- account deletion ---------------------------------------------------------------


def forget_user(db: sqlite3.Connection, user_id: str) -> int:
    """In the caller's transaction, before the user's suggestions are deleted:
    take their login off the community listings they suggested, and their id
    off the suggestions they reviewed as an admin. Returns listings changed."""
    changed = 0
    for (uid,) in db.execute("SELECT uid FROM suggestions WHERE user_id = ? AND uid IS NOT NULL",
                             (user_id,)).fetchall():
        changed += _uncredit(db, uid)
    db.execute("UPDATE suggestions SET reviewed_by = ? WHERE reviewed_by = ?", (DELETED, user_id))
    return changed
