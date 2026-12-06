"""Accounts: server-side sessions, invite codes, and the admin's user list.

Sessions. The cookie holds a random token; the ``sessions`` table holds only
its SHA-256, so neither a database copy nor a log of the table can be used to
sign in. A session ends after ``IDLE`` without use, after ``LIFETIME`` in any
case, at logout, when its user is disabled or deleted, or when the user signs
out everywhere. ``last_seen_at`` is written at most every ``SEEN_EVERY``, so a
busy session costs one write per ten minutes, not one per request.

Invites. ``LOGR_SIGNUP=invite`` admits a new account only with an unused,
unexpired code; the code is consumed in the same transaction that creates the
account (``logr.auth``), so one code makes one account even when two people
race. Only the code's hash is stored: the code is shown once, at creation.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from logr import migrations

IDLE = timedelta(days=14)
LIFETIME = timedelta(days=90)
SEEN_EVERY = timedelta(minutes=10)
INVITE_DAYS = 14
MAX_INVITE_DAYS = 90
_UA_MAX = 200


def utcnow() -> datetime:
    """The clock (tests replace it)."""
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ------------------------------------------------------------------ sessions


@dataclass(frozen=True)
class Session:
    id: int
    user_id: str
    created_at: datetime
    last_seen_at: datetime
    user_agent: str | None


def _expired(created_at: str, last_seen_at: str, now: datetime) -> bool:
    return now - _parse(last_seen_at) >= IDLE or now - _parse(created_at) >= LIFETIME


def start_session(db: sqlite3.Connection, user_id: str, user_agent: str | None = None) -> str:
    """A new session for ``user_id``; returns the token for the cookie."""
    migrations.migrate(db)
    token = secrets.token_urlsafe(32)
    now = iso(utcnow())
    with db:
        db.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, last_seen_at, user_agent) VALUES (?,?,?,?,?)",
            (token_hash(token), user_id, now, now, (user_agent or "")[:_UA_MAX] or None))
    return token


def session_user(db: sqlite3.Connection, token: str, *, migrate: bool = True) -> tuple[int, sqlite3.Row] | None:
    """(session id, user row) for a live session token, else None. An expired
    session, or one whose user is disabled, is deleted on the way.
    ``migrate=False``: the caller knows the schema is current (the web server
    migrated it when it started), which saves a statement on every request."""
    if migrate:
        migrations.migrate(db)
    cur = db.cursor()
    cur.row_factory = sqlite3.Row
    row = cur.execute(
        "SELECT s.id AS sid, s.created_at AS s_created, s.last_seen_at, u.id, u.provider, u.login, u.name,"
        " u.avatar_url, u.disabled_at FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?",
        (token_hash(token),)).fetchone()
    if row is None:
        return None
    now = utcnow()
    if row["disabled_at"] or _expired(row["s_created"], row["last_seen_at"], now):
        with db:
            db.execute("DELETE FROM sessions WHERE id = ?", (row["sid"],))
        return None
    if now - _parse(row["last_seen_at"]) >= SEEN_EVERY:
        with db:
            db.execute("UPDATE sessions SET last_seen_at = ? WHERE id = ?", (iso(now), row["sid"]))
    return row["sid"], row


def has_session(db: sqlite3.Connection, token: str) -> bool:
    """Whether ``token`` names a stored session (live or not yet cleaned up);
    read-only, for the rate limiter."""
    return db.execute("SELECT 1 FROM sessions WHERE token_hash = ?", (token_hash(token),)).fetchone() is not None


def end_session(db: sqlite3.Connection, token: str) -> bool:
    migrations.migrate(db)
    with db:
        return db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),)).rowcount > 0


def sessions_of(db: sqlite3.Connection, user_id: str) -> list[Session]:
    """The user's live sessions, most recently used first."""
    migrations.migrate(db)
    now = utcnow()
    rows = db.execute("SELECT id, user_id, created_at, last_seen_at, user_agent FROM sessions WHERE user_id = ?"
                      " ORDER BY last_seen_at DESC, id DESC", (user_id,)).fetchall()
    return [Session(r[0], r[1], _parse(r[2]), _parse(r[3]), r[4]) for r in rows if not _expired(r[2], r[3], now)]


def revoke(db: sqlite3.Connection, user_id: str, session_id: int) -> bool:
    """End one of the user's sessions (someone else's id is "not found")."""
    migrations.migrate(db)
    with db:
        return db.execute("DELETE FROM sessions WHERE id = ? AND user_id = ?", (session_id, user_id)).rowcount > 0


def revoke_all(db: sqlite3.Connection, user_id: str) -> int:
    migrations.migrate(db)
    with db:
        return db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,)).rowcount


def expired_sessions(db: sqlite3.Connection, now: datetime) -> list[int]:
    return [r[0] for r in db.execute("SELECT id, created_at, last_seen_at FROM sessions")
            if _expired(r[1], r[2], now)]


# ------------------------------------------------------------------- invites


@dataclass(frozen=True)
class Invite:
    id: int
    note: str
    created_by: str
    created_at: datetime
    expires_at: datetime | None
    used_by: str | None
    used_at: datetime | None

    def status(self, now: datetime) -> Literal["open", "used", "expired"]:
        if self.used_at is not None:
            return "used"
        if self.expires_at is not None and self.expires_at <= now:
            return "expired"
        return "open"


def _invite(r: sqlite3.Row | tuple) -> Invite:
    return Invite(r[0], r[1], r[2], _parse(r[3]), _parse(r[4]) if r[4] else None, r[5],
                  _parse(r[6]) if r[6] else None)


_INVITE_COLS = "id, note, created_by, created_at, expires_at, used_by, used_at"


def create_invite(db: sqlite3.Connection, created_by: str, *, note: str = "",
                  days: int = INVITE_DAYS) -> tuple[Invite, str]:
    """A new single-use code, valid for ``days``; returns it with the code
    (shown once: only its hash is stored)."""
    if not 1 <= days <= MAX_INVITE_DAYS:
        raise ValueError(f"an invite lasts 1 to {MAX_INVITE_DAYS} days")
    migrations.migrate(db)
    code = secrets.token_urlsafe(12)
    now = utcnow()
    with db:
        cur = db.execute(
            "INSERT INTO invites (code_hash, note, created_by, created_at, expires_at) VALUES (?,?,?,?,?)",
            (token_hash(code), note.strip()[:200], created_by, iso(now), iso(now + timedelta(days=days))))
    invite = get_invite(db, cur.lastrowid or 0)
    assert invite is not None
    return invite, code


def get_invite(db: sqlite3.Connection, invite_id: int) -> Invite | None:
    r = db.execute(f"SELECT {_INVITE_COLS} FROM invites WHERE id = ?", (invite_id,)).fetchone()
    return _invite(r) if r else None


def invites(db: sqlite3.Connection) -> list[Invite]:
    migrations.migrate(db)
    return [_invite(r) for r in db.execute(f"SELECT {_INVITE_COLS} FROM invites ORDER BY id DESC")]


def delete_invite(db: sqlite3.Connection, invite_id: int) -> bool:
    migrations.migrate(db)
    with db:
        return db.execute("DELETE FROM invites WHERE id = ?", (invite_id,)).rowcount > 0


def consume_invite(db: sqlite3.Connection, code: str, user_id: str) -> bool:
    """Mark the code used by ``user_id`` if it's unused and unexpired. Doesn't
    commit: call it inside the transaction that creates the account."""
    now = iso(utcnow())
    return db.execute(
        "UPDATE invites SET used_by = ?, used_at = ? WHERE code_hash = ? AND used_at IS NULL"
        " AND (expires_at IS NULL OR expires_at > ?)", (user_id, now, token_hash(code.strip()), now)).rowcount == 1


# --------------------------------------------------------------------- users


@dataclass(frozen=True)
class UserSummary:
    id: str
    provider: str
    login: str
    name: str
    created_at: datetime
    last_login_at: datetime | None
    disabled_at: datetime | None
    tracked: int
    sessions: int


def list_users(db: sqlite3.Connection) -> list[UserSummary]:
    migrations.migrate(db)
    rows = db.execute(  # what's tracked counts, not what's in the trash (Phase 9.4)
        "SELECT u.id, u.provider, u.login, u.name, u.created_at, u.last_login_at, u.disabled_at,"
        " (SELECT COUNT(*) FROM tracked t WHERE t.scope_id = 'u:' || u.id AND t.deleted_at IS NULL),"
        " (SELECT COUNT(*) FROM sessions s WHERE s.user_id = u.id)"
        " FROM users u ORDER BY u.created_at, u.id").fetchall()
    return [UserSummary(r[0], r[1], r[2], r[3], _parse(r[4]), _parse(r[5]) if r[5] else None,
                        _parse(r[6]) if r[6] else None, r[7], r[8]) for r in rows]


def set_disabled(db: sqlite3.Connection, user_id: str, disabled: bool) -> bool:
    """Disable (ending every session) or re-enable an account; False if there's
    no such user."""
    migrations.migrate(db)
    with db:
        n = db.execute("UPDATE users SET disabled_at = ? WHERE id = ?",
                       (iso(utcnow()) if disabled else None, user_id)).rowcount
        if n and disabled:
            db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    return n > 0
