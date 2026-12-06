"""Reminder emails go only to addresses their user has confirmed.

Anyone can type any address into a form; without this, Logr would send
reminders to people who never asked for them. Setting ``notify_email`` (in
oauth mode) sends one message with a link; opening it confirms the address.
A permanent delivery failure (an SMTP 5xx for the recipient) marks the address
bounced, and Logr stops sending to it until it's confirmed again.

The single user of local mode (``user_id == "local"``) runs the server and is
exempt.
"""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Literal

from logr import migrations
from logr.accounts import iso, token_hash, utcnow

LINK_TTL = timedelta(hours=48)
LOCAL_USER = "local"

State = Literal["confirmed", "pending", "bounced", "unconfirmed"]


def needs_confirmation(user_id: str) -> bool:
    return user_id != LOCAL_USER


def state(db: sqlite3.Connection, user_id: str, address: str) -> State:
    migrations.migrate(db)
    row = db.execute("SELECT token_hash, confirmed_at, bounced_at FROM email_addresses WHERE user_id=? AND address=?",
                     (user_id, address)).fetchone()
    if row is None:
        return "unconfirmed"
    if row[2]:
        return "bounced"
    if row[1]:
        return "confirmed"
    return "pending" if row[0] else "unconfirmed"


def usable_prefs(db: sqlite3.Connection, user_id: str, prefs: Mapping[str, str]) -> dict[str, str]:
    """``prefs`` without ``notify_email`` unless Logr may send to it."""
    out = dict(prefs)
    email = (out.get("notify_email") or "").strip()
    if email and needs_confirmation(user_id) and state(db, user_id, email) != "confirmed":
        out.pop("notify_email", None)
    return out


def start(db: sqlite3.Connection, user_id: str, address: str) -> str:
    """A new confirmation token for ``address`` (the previous link stops
    working; other unconfirmed addresses of the user are dropped)."""
    migrations.migrate(db)
    token = secrets.token_urlsafe(32)
    with db:
        db.execute("DELETE FROM email_addresses WHERE user_id=? AND address<>? AND confirmed_at IS NULL",
                   (user_id, address))
        db.execute(
            "INSERT INTO email_addresses (user_id, address, token_hash, token_created_at) VALUES (?,?,?,?)"
            " ON CONFLICT(user_id, address) DO UPDATE SET token_hash=excluded.token_hash,"
            " token_created_at=excluded.token_created_at, confirmed_at=NULL, bounced_at=NULL",
            (user_id, address, token_hash(token), iso(utcnow())))
    return token


def confirm(db: sqlite3.Connection, token: str) -> tuple[str, str] | None:
    """Confirm the address the token was sent to; (user_id, address), or None
    for an unknown, used or expired token."""
    migrations.migrate(db)
    row = db.execute("SELECT user_id, address, token_created_at FROM email_addresses WHERE token_hash=?",
                     (token_hash(token),)).fetchone()
    if row is None or utcnow() - datetime.fromisoformat(row[2].replace("Z", "+00:00")) > LINK_TTL:
        return None
    with db:
        db.execute("UPDATE email_addresses SET confirmed_at=?, bounced_at=NULL, token_hash=NULL,"
                   " token_created_at=NULL WHERE user_id=? AND address=?", (iso(utcnow()), row[0], row[1]))
    return row[0], row[1]


def mark_bounced(db: sqlite3.Connection, user_id: str, address: str) -> None:
    migrations.migrate(db)
    with db:
        db.execute("UPDATE email_addresses SET bounced_at=? WHERE user_id=? AND address=?",
                   (iso(utcnow()), user_id, address))


def has_confirmed(db: sqlite3.Connection, user_id: str) -> bool:
    """The user has an address they confirmed that doesn't bounce (the local
    user is exempt). Phase 10.1: only they may have text read by the AI
    provider (``extract.email_verified``), so an account made in a moment
    can't spend the server's budget."""
    if not needs_confirmation(user_id):
        return True
    migrations.migrate(db)
    return db.execute("SELECT 1 FROM email_addresses WHERE user_id=? AND confirmed_at IS NOT NULL"
                      " AND bounced_at IS NULL LIMIT 1", (user_id,)).fetchone() is not None
