"""Personal access tokens (Phase 10.2): how the browser extension, or a
person's own script, sends text to Logr as them.

A token is random, shown once when it's made, and stored only as its SHA-256
(``accounts.token_hash``) with its first few characters (``prefix``) so the
user can tell their tokens apart; neither a copy of the database nor its
export can be used to sign in. It looks like ``logr_pat_<43 characters>``: the
fixed start lets logs blank it (``logging_config.redact``) and lets a secret
scanner recognise one that leaked.

``Authorization: Bearer <token>`` signs a request in as its user (``logr.auth``),
but only on the routes in ``TOKEN_ROUTES``: sending text to read and reading
your drafts. Every other route refuses a token with 403, whatever it is, so a
leaked token can't delete the account, make more tokens, change settings or
read the tracked list. A token that was revoked or has expired, or whose
account is disabled or gone, gets 401: ``user_of`` checks the database on every
request, as sessions are checked. ``last_used_at`` is written at most every
``USED_EVERY``.
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from logr import accounts, limits, migrations
from logr.accounts import iso, token_hash

PREFIX = "logr_pat_"
SHOWN = 4  # characters of the random part kept, after PREFIX, to tell tokens apart
MAX_DAYS = 366  # the longest expiry offered; none at all is allowed too
USED_EVERY = timedelta(minutes=1)
LOCAL_USER = "local"

# The routes a token may call: (method, path as the app declares it). Kept
# narrow on purpose; every other route answers a token with 403.
TOKEN_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/me"),  # who the token is: the extension's "Test connection"
    # Phase 10 (b): send text or a page's address and get a draft back, then read it
    ("POST", "/api/ingest"),
    ("GET", "/api/ingest/drafts"),
    ("GET", "/api/ingest/drafts/{draft_id}"),
})


@dataclass(frozen=True)
class ApiToken:
    id: int
    name: str
    prefix: str
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None

    def expired(self, now: datetime) -> bool:
        return self.expires_at is not None and self.expires_at <= now


_COLS = "id, name, prefix, created_at, last_used_at, expires_at, revoked_at"


def _parse(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def _token(r: sqlite3.Row | tuple) -> ApiToken:
    return ApiToken(r[0], r[1], r[2], _parse(r[3]) or accounts.utcnow(), _parse(r[4]), _parse(r[5]), _parse(r[6]))


def clean_name(name: str) -> str:
    """The name as stored: one line, trimmed, 1 to ``API_TOKEN_NAME_CHARS`` characters."""
    name = name.strip()
    if not name:
        raise limits.LimitReached("give the token a name, e.g. the browser it's for")
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise limits.LimitReached("a token's name is one line of text")
    limits.check_text("a token's name", name, limits.API_TOKEN_NAME_CHARS)
    return name


def _working(db: sqlite3.Connection, user_id: str, now: str) -> int:
    return db.execute("SELECT COUNT(*) FROM api_tokens WHERE user_id = ? AND revoked_at IS NULL"
                      " AND (expires_at IS NULL OR expires_at > ?)", (user_id, now)).fetchone()[0]


def create(db: sqlite3.Connection, user_id: str, name: str, *, days: int | None) -> tuple[ApiToken, str]:
    """A new token for ``user_id`` that works for ``days`` (None: until revoked).
    Returns it with the token itself, which is never available again.
    ``LimitReached`` for a bad name or past ``API_TOKENS_MAX`` working tokens."""
    name = clean_name(name)
    if days is not None and not 1 <= days <= MAX_DAYS:
        raise limits.LimitReached(f"a token lasts 1 to {MAX_DAYS} days, or until you revoke it")
    migrations.migrate(db)
    token = PREFIX + secrets.token_urlsafe(32)
    now = accounts.utcnow()
    with db:
        limits.check_count(_working(db, user_id, iso(now)), limits.API_TOKENS_MAX,
                           "access tokens (revoke one you no longer use)")
        cur = db.execute(
            "INSERT INTO api_tokens (user_id, name, token_hash, prefix, created_at, expires_at) VALUES (?,?,?,?,?,?)",
            (user_id, name, token_hash(token), token[:len(PREFIX) + SHOWN], iso(now),
             iso(now + timedelta(days=days)) if days is not None else None))
    row = db.execute(f"SELECT {_COLS} FROM api_tokens WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _token(row), token


def tokens_of(db: sqlite3.Connection, user_id: str) -> list[ApiToken]:
    """The user's tokens that aren't revoked (expired ones too, until they're
    pruned, so the user sees why one stopped working), newest first."""
    migrations.migrate(db)
    return [_token(r) for r in db.execute(
        f"SELECT {_COLS} FROM api_tokens WHERE user_id = ? AND revoked_at IS NULL ORDER BY id DESC", (user_id,))]


def revoke(db: sqlite3.Connection, user_id: str, token_id: int) -> bool:
    """Stop one of the user's tokens at once (someone else's, or one already
    revoked, is "not found"). The record stays until it's pruned."""
    migrations.migrate(db)
    with db:
        return db.execute("UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                          (iso(accounts.utcnow()), token_id, user_id)).rowcount > 0


def user_of(db: sqlite3.Connection, token: str, *, local_mode: bool) -> sqlite3.Row | None:
    """The account a working token signs in as: a row with the token's
    ``user_id`` and, in OAuth mode, the user's ``id, provider, login, name,
    avatar_url``. None for an unknown, revoked or expired token, and for one
    whose account is disabled or gone (in local mode, any but the local
    user's). Notes the use, at most every ``USED_EVERY``. The schema must be
    current (the server migrates it at start)."""
    if not token.startswith(PREFIX):
        return None
    cur = db.cursor()
    cur.row_factory = sqlite3.Row
    row = cur.execute(
        "SELECT t.id AS tid, t.user_id, t.expires_at, t.revoked_at, t.last_used_at, u.id, u.provider, u.login,"
        " u.name, u.avatar_url, u.disabled_at FROM api_tokens t LEFT JOIN users u ON u.id = t.user_id"
        " WHERE t.token_hash = ?", (token_hash(token),)).fetchone()
    if row is None or row["revoked_at"]:
        return None
    now = accounts.utcnow()
    expires = _parse(row["expires_at"])
    if expires is not None and expires <= now:
        return None
    if local_mode:
        if row["user_id"] != LOCAL_USER:
            return None
    elif row["id"] is None or row["disabled_at"]:
        return None
    used = _parse(row["last_used_at"])
    if used is None or now - used >= USED_EVERY:
        with db:
            db.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (iso(now), row["tid"]))
    return row


def owner(db: sqlite3.Connection, token: str) -> str | None:
    """Whose token this is, if it's stored and not revoked; read-only, for the
    rate limiter (which keys a token's writes by its user)."""
    if not token.startswith(PREFIX):
        return None
    row = db.execute("SELECT user_id FROM api_tokens WHERE token_hash = ? AND revoked_at IS NULL",
                     (token_hash(token),)).fetchone()
    return row[0] if row else None
