"""Leases kept in the SQLite file, so a lock holds across processes.

``SYNC`` and ``NOTIFY`` are the two jobs that must never overlap, whichever
process (CLI, scheduler, web worker) runs them.

Only one sync may run at a time, whoever starts it: ``logr sync``, the scheduler
(``serve --schedule`` or ``logr daemon``, possibly another process), or "Sync
now" in the dashboard. Two concurrent syncs both count a listing they don't see
as a miss, which delists listings early.

A lease expires after ``ttl`` so a process that dies mid-sync can't block syncs
forever. Release is by owner token, so a holder can't free someone else's lease.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

SYNC = "sync"
SYNC_TTL = timedelta(hours=2)  # far longer than a sync takes (~3 min with detail pages)
NOTIFY = "notify"  # one notification pass at a time (several web workers may run the scheduler)
NOTIFY_TTL = timedelta(minutes=30)

SCHEMA = """
CREATE TABLE IF NOT EXISTS locks (
    name        TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Lease:
    name: str
    owner: str  # "<label>:<pid>:<random>"
    acquired_at: datetime
    expires_at: datetime


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _ensure(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    db.commit()


def acquire(db: sqlite3.Connection, name: str, label: str, ttl: timedelta,
            now: datetime | None = None) -> Lease | None:
    """Take the lease ``name``, or None if someone else holds an unexpired one."""
    now = now or _now()
    _ensure(db)
    owner = f"{label}:{os.getpid()}:{secrets.token_hex(4)}"
    db.commit()  # BEGIN fails inside an open implicit transaction
    db.execute("BEGIN IMMEDIATE")  # write lock: two processes can't both see it free
    try:
        row = db.execute("SELECT expires_at FROM locks WHERE name=?", (name,)).fetchone()
        if row is not None and datetime.fromisoformat(row[0]) > now:
            db.rollback()
            return None
        db.execute("INSERT OR REPLACE INTO locks (name, owner, acquired_at, expires_at) VALUES (?,?,?,?)",
                   (name, owner, _iso(now), _iso(now + ttl)))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return Lease(name, owner, now, now + ttl)


def release(db: sqlite3.Connection, lease: Lease) -> None:
    _ensure(db)
    with db:
        db.execute("DELETE FROM locks WHERE name=? AND owner=?", (lease.name, lease.owner))


def holder(db: sqlite3.Connection, name: str, now: datetime | None = None) -> Lease | None:
    """The unexpired lease on ``name``, if any."""
    now = now or _now()
    _ensure(db)
    row = db.execute("SELECT owner, acquired_at, expires_at FROM locks WHERE name=?", (name,)).fetchone()
    if row is None:
        return None
    expires = datetime.fromisoformat(row[2])
    if expires <= now:
        return None
    return Lease(name, row[0], datetime.fromisoformat(row[1]), expires)


@contextmanager
def held(db: sqlite3.Connection, name: str, label: str, ttl: timedelta) -> Iterator[Lease | None]:
    """``with held(...) as lease:`` — ``lease`` is None when someone else has it."""
    lease = acquire(db, name, label, ttl)
    try:
        yield lease
    finally:
        if lease is not None:
            release(db, lease)


def busy_message(lease: Lease) -> str:
    label = lease.owner.split(":", 1)[0]
    return f"a sync is already running (started by {label} at {lease.acquired_at:%H:%M} UTC)"
