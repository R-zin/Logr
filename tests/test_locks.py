"""logr.locks: one lease per name across connections (= processes), with expiry."""

import sqlite3
from datetime import UTC, datetime, timedelta

from logr import locks

T = datetime(2026, 12, 3, 10, tzinfo=UTC)
TTL = timedelta(hours=2)


def conn(path):
    return sqlite3.connect(str(path), timeout=5)


def test_second_connection_cannot_take_a_held_lease(tmp_path):
    a, b = conn(tmp_path / "l.db"), conn(tmp_path / "l.db")
    lease = locks.acquire(a, locks.SYNC, "cli", TTL, now=T)
    assert lease is not None and lease.owner.startswith("cli:")
    assert locks.acquire(b, locks.SYNC, "scheduler", TTL, now=T + timedelta(minutes=5)) is None
    assert locks.holder(b, locks.SYNC, now=T).owner == lease.owner
    locks.release(a, lease)
    assert locks.holder(b, locks.SYNC, now=T) is None
    assert locks.acquire(b, locks.SYNC, "scheduler", TTL, now=T) is not None


def test_expired_lease_is_taken_over(tmp_path):
    # a process that died mid-sync doesn't block syncs forever
    a, b = conn(tmp_path / "l.db"), conn(tmp_path / "l.db")
    locks.acquire(a, locks.SYNC, "cli", TTL, now=T)
    assert locks.holder(b, locks.SYNC, now=T + TTL) is None
    assert locks.acquire(b, locks.SYNC, "scheduler", TTL, now=T + TTL) is not None


def test_release_only_frees_your_own_lease(tmp_path):
    a = conn(tmp_path / "l.db")
    old = locks.acquire(a, locks.SYNC, "cli", TTL, now=T)
    new = locks.acquire(a, locks.SYNC, "scheduler", TTL, now=T + TTL)  # old one expired
    locks.release(a, old)  # the late original holder finishing must not free the new lease
    assert locks.holder(a, locks.SYNC, now=T + TTL).owner == new.owner


def test_held_context_manager(tmp_path):
    a, b = conn(tmp_path / "l.db"), conn(tmp_path / "l.db")
    with locks.held(a, locks.SYNC, "cli", TTL) as lease:
        assert lease is not None
        with locks.held(b, locks.SYNC, "scheduler", TTL) as other:
            assert other is None
    assert locks.holder(b, locks.SYNC) is None


def test_busy_message_names_the_holder():
    lease = locks.Lease(locks.SYNC, "scheduler:123:ab", T, T + TTL)
    assert locks.busy_message(lease) == "a sync is already running (started by scheduler at 10:00 UTC)"
